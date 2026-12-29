"""Offline geodesic profiles over the aligned elevation and cover layers."""

import bisect
import json
import math
from collections import defaultdict
from contextlib import contextmanager
from functools import lru_cache
from pathlib import Path

import numpy as np
import rasterio
from geographiclib.geodesic import Geodesic
from rasterio.warp import transform
from rasterio.windows import Window

from .block_codec import BLOCK
from .grid import CODES, LAYERS, reference_grid
from .pack import MapReader
from .sources import reference_sources

MAX_SAMPLES = 100_000
MAX_INTERVALS = 500_000
# Densify geodesics until the projected chord is close enough for pixel traversal.
CURVE_TOLERANCE_PIXELS = 0.02
MAX_CHORD_METRES = 10_000


def _coordinates(path):
    obj = json.loads(Path(path).read_text(encoding="utf-8-sig"))
    if not isinstance(obj, dict) or "crs" in obj:
        raise ValueError("Use WGS84 GeoJSON without a CRS override")
    if obj.get("type") == "FeatureCollection":
        features = obj.get("features")
        if not isinstance(features, list) or len(features) != 1:
            raise ValueError("Expected a single LineString feature")
        obj = features[0]
    if isinstance(obj, dict) and obj.get("type") == "Feature":
        obj = obj.get("geometry")
    if not isinstance(obj, dict) or obj.get("type") != "LineString":
        raise ValueError("Expected a GeoJSON LineString")
    raw = obj.get("coordinates")
    if not isinstance(raw, list) or not 2 <= len(raw) <= MAX_SAMPLES:
        raise ValueError(f"Expected 2 to {MAX_SAMPLES} line vertices")
    points = []
    for item in raw:
        if (
            not isinstance(item, list)
            or len(item) < 2
            or any(type(v) not in (int, float) for v in item[:2])
            or not (-180 <= item[0] <= 180 and -90 <= item[1] <= 90)
        ):
            raise ValueError("Invalid line position. Use longitude, latitude")
        point = tuple(item[:2])
        if points and abs(point[0] - points[-1][0]) >= 180:
            raise ValueError("Split line segments at the antimeridian")
        if not points or points[-1] != point:
            points.append(point)
    return points


@contextmanager
def _surface(map_path):
    path = Path(map_path)
    if path.is_dir() and (path / "manifest.json").is_file():
        path = path / "map"
    if path.is_dir():
        path = path / "reference.tif"
    if path.suffix.lower() == ".gbk":
        with MapReader(path) as reader:
            yield (
                reader.grid,
                reader.decoded_sources(),
                lambda row, col, h, w: reader.window(row, col, h, w, layers=LAYERS[:2]),
            )
    else:
        if not path.is_file():
            raise ValueError("Expected a local map, reference.tif or .gbk")
        with rasterio.open(path, driver="GTiff") as ds:
            grid = reference_grid(ds)
            sources = reference_sources(ds, grid)

            def read(row, col, h, w):
                return ds.read(
                    (1, 2),
                    window=Window(col, row, w, h),
                    out_dtype="float32",
                    masked=True,
                ).filled(np.nan)

            yield grid, sources, read


def _geometry(points):
    legs = []
    offsets = [0.0]
    for start, finish in zip(points, points[1:]):
        line = Geodesic.WGS84.InverseLine(start[1], start[0], finish[1], finish[0])
        if line.s13 > 0:
            legs.append((line, start, finish))
            offsets.append(offsets[-1] + line.s13)
    return legs, offsets


def _position(leg, distance):
    line, start, finish = leg
    if distance <= 0:
        return start
    if distance >= line.s13:
        return finish
    result = line.Position(
        distance, Geodesic.LATITUDE | Geodesic.LONGITUDE | Geodesic.LONG_UNROLL
    )
    return result["lon2"], result["lat2"]


def _query_pixels(grid, longitudes, latitudes):
    if grid.crs != "EPSG:4326":
        longitudes, latitudes = transform("EPSG:4326", grid.crs, longitudes, latitudes)
    t = grid.transform
    cols = (np.asarray(longitudes) - t.c) / t.a
    rows = (np.asarray(latitudes) - t.f) / t.e
    if not np.isfinite(cols).all() or not np.isfinite(rows).all():
        raise ValueError("Line falls outside the valid domain of the map projection")
    # Inverse projection can move an exact pixel boundary by a few floating-point bits.
    cols = np.where(np.abs(cols - np.rint(cols)) < 1e-8, np.rint(cols), cols)
    rows = np.where(np.abs(rows - np.rint(rows)) < 1e-8, np.rint(rows), rows)
    return list(zip(cols, rows))


def _chords(leg, pixels):
    """Yield arc chainages and their projected chord endpoints."""
    span = leg[0].s13
    start, end = pixels([leg[1], leg[2]])
    todo = [(0.0, span, start, end, 0)]
    while todo:
        lo, hi, a, b, depth = todo.pop()
        mid = (lo + hi) / 2
        m = pixels([_position(leg, mid)])[0]
        error = math.hypot(m[0] - (a[0] + b[0]) / 2, m[1] - (a[1] + b[1]) / 2)
        if hi - lo <= MAX_CHORD_METRES and error <= CURVE_TOLERANCE_PIXELS:
            yield lo, hi, a, b
        else:
            if depth >= 30:
                raise ValueError("Cannot resolve this line on the map grid")
            todo.append((mid, hi, m, b, depth + 1))
            todo.append((lo, mid, a, m, depth + 1))


def _cuts(a, b, limit):
    """Parameters where the chord intersects integer pixel boundaries."""
    if a != b:
        left = max(0, math.ceil(min(a, b)))
        right = min(limit, math.floor(max(a, b)))
        for boundary in range(left, right + 1):
            t = (boundary - a) / (b - a)
            if 0 < t < 1:
                yield t


def _intervals(grid, legs, offsets, pixels, read_pixel):
    result = []
    trace_parts = 0
    for offset, leg in zip(offsets, legs):
        for lo, hi, a, b in _chords(leg, pixels):
            cuts = sorted(
                {
                    0.0,
                    1.0,
                    *_cuts(a[0], b[0], grid.width),
                    *_cuts(a[1], b[1], grid.height),
                }
            )
            for u, v in zip(cuts, cuts[1:]):
                if v - u < 1e-12:
                    continue
                trace_parts += 1
                if trace_parts > MAX_INTERVALS:
                    raise ValueError(
                        f"Route crosses more than {MAX_INTERVALS} trace intervals"
                    )
                t = (u + v) / 2
                height, cover, surface = read_pixel(
                    a[0] + t * (b[0] - a[0]), a[1] + t * (b[1] - a[1])
                )
                start, end = offset + lo + u * (hi - lo), offset + lo + v * (hi - lo)
                state = (surface, cover, height is not None)
                if result and result[-1][2] == state:
                    result[-1] = (result[-1][0], end, state)
                else:
                    result.append((start, end, state))
    return [
        {
            "start_m": start,
            "end_m": end,
            "surface": surface,
            "worldcover": cover,
            "elevation_valid": valid,
        }
        for start, end, (surface, cover, valid) in result
    ]


def profile(map_path, line_path, step_m):
    """Return geodesic samples and classified spans along one WGS84 LineString."""
    if not math.isfinite(step_m) or step_m <= 0:
        raise ValueError("Use a positive finite --step-m")
    points = _coordinates(line_path)
    legs, offsets = _geometry(points)
    length = offsets[-1]
    if length / step_m > MAX_SAMPLES - 1:
        raise ValueError(f"Profile exceeds {MAX_SAMPLES} samples. Increase --step-m")
    distances = [0.0]
    if length:
        distances.extend(
            k * step_m
            for k in range(1, math.ceil(length / step_m))
            if k * step_m < length
        )
        if len(distances) > 1 and math.isclose(
            distances[-1], length, rel_tol=0, abs_tol=1e-8
        ):
            distances[-1] = length
        else:
            distances.append(length)

    with _surface(map_path) as (grid, sources, window):

        @lru_cache(maxsize=16)
        def read_block(row, col):
            data = window(
                row, col, min(BLOCK, grid.height - row), min(BLOCK, grid.width - col)
            )
            if (
                np.isinf(data).any()
                or not np.isin(data[1][np.isfinite(data[1])], list(CODES)).all()
            ):
                raise ValueError("Invalid elevation or WorldCover values in profile")
            return data

        def pixels(coords):
            lon, lat = zip(*coords)
            return _query_pixels(grid, list(lon), list(lat))

        def read_pixel(x, y):
            if not (0 <= x < grid.width and 0 <= y < grid.height):
                return None, None, "outside_package"
            row, col = int(y), int(x)
            r0, c0 = row // BLOCK * BLOCK, col // BLOCK * BLOCK
            height, cover = read_block(r0, c0)[:, row - r0, col - c0]
            dem = float(height) if np.isfinite(height) else None
            code = int(cover) if np.isfinite(cover) else None
            surface = "unknown" if code is None else "water" if code == 80 else "land"
            return dem, code, surface

        coords = []
        for distance in distances:
            if not legs or distance == 0:
                coords.append(points[0])
            elif distance == length:
                coords.append(points[-1])
            else:
                index = bisect.bisect_right(offsets, distance) - 1
                coords.append(_position(legs[index], distance - offsets[index]))
        rows = []
        for distance, (lon, lat), (x, y) in zip(distances, coords, pixels(coords)):
            height, cover, surface = read_pixel(x, y)
            rows.append(
                {
                    "distance_m": distance,
                    "lon": lon,
                    "lat": lat,
                    "elevation_m": height,
                    "worldcover": cover,
                    "surface": surface,
                }
            )
        intervals = _intervals(grid, legs, offsets, pixels, read_pixel)
        lengths = defaultdict(float)
        for item in intervals:
            lengths[item["surface"]] += item["end_m"] - item["start_m"]
        dx, dy, _ = grid.spacing()
        return {
            "crs": grid.crs,
            "length_m": length,
            "step_m": step_m,
            "method": "WGS84 geodesic distance, aligned reference cells, projected chord intersections",
            "chord_midpoint_tolerance_pixels": CURVE_TOLERANCE_PIXELS,
            "reference_pixel_m_at_map_center": [float(dx[grid.height // 2, 0]), dy],
            "sources": sources,
            "surface_length_m": dict(lengths),
            "samples": rows,
            "segments": intervals,
        }
