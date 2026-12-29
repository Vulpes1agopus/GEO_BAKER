"""Offline, area-weighted summaries of map pixels, with optional polygon zones."""

import csv
import json
import math
from collections import Counter
from pathlib import Path

import numpy as np
import rasterio
from rasterio.features import geometry_mask
from rasterio.warp import transform as project
from rasterio.warp import transform_geom
from rasterio.windows import Window, transform

from .grid import reference_grid
from .pack import MapReader
from .population import POPULATION_SUPPORT, game_density, read_support
from .sources import read_reference


def _zones(path, grid):
    if path is None:
        yield "map", None, False, (0, 0, grid.height, grid.width)
        return
    try:
        from shapely import get_coordinates
        from shapely.errors import GEOSException
        from shapely.geometry import box, shape
    except ImportError as exc:
        raise ValueError("Install shapely>=2 for --regions") from exc
    doc = json.loads(Path(path).read_text(encoding="utf-8-sig"))
    if (
        not isinstance(doc, dict)
        or doc.get("type") != "FeatureCollection"
        or "crs" in doc
        or not isinstance(doc.get("features"), list)
        or not doc["features"]
    ):
        raise ValueError(
            "Expected a nonempty WGS84 GeoJSON FeatureCollection without a crs override"
        )
    frame = box(*grid.bounds)
    for number, f in enumerate(doc["features"], 1):
        try:
            if f["type"] != "Feature" or f["geometry"]["type"] not in (
                "Polygon",
                "MultiPolygon",
            ):
                raise ValueError
            geom = shape(f["geometry"])
            name = str((f.get("properties") or {}).get("name") or f.get("id", number))
            if (
                geom.is_empty
                or not geom.is_valid
                or not box(-180, -90, 180, 90).covers(geom)
            ):
                raise ValueError
            for part in getattr(geom, "geoms", [geom]):
                for ring in [part.exterior, *part.interiors]:
                    coords = get_coordinates(ring)
                    if not np.array_equal(coords[0], coords[-1]) or np.any(
                        np.abs(np.diff(coords[:, 0])) > 180
                    ):
                        raise ValueError
        except (
            ValueError,
            TypeError,
            IndexError,
            AttributeError,
            KeyError,
            GEOSException,
        ) as exc:
            raise ValueError(
                f"Invalid polygon in feature {number}. Split dateline crossings first."
            ) from exc
        if grid.crs != "EPSG:4326":
            clipped_geom = geom.intersection(frame)
            if clipped_geom.area <= 0:
                yield (
                    name,
                    shape({"type": "Polygon", "coordinates": []}),
                    True,
                    (0, 0, 0, 0),
                )
                continue
            clipped = not frame.covers(geom)
            geom = shape(
                transform_geom("EPSG:4326", grid.crs, clipped_geom.segmentize(0.01))
            )
            clipped = clipped or not box(*grid.extent).covers(geom)
        else:
            clipped = not frame.covers(geom)
        yield name, geom, clipped, _zone_window(geom, grid)


def _zone_window(geom, grid):
    if geom.is_empty or geom.area <= 0:
        return (0, 0, 0, 0)
    w, s, e, n = geom.bounds
    inv = ~grid.transform
    c, r = inv.a * w + inv.c, inv.e * n + inv.f
    end_c, end_r = inv.a * e + inv.c, inv.e * s + inv.f
    r, c = max(0, math.floor(r)), max(0, math.floor(c))
    h = max(0, min(grid.height, math.ceil(end_r)) - r)
    width = max(0, min(grid.width, math.ceil(end_c)) - c)
    return r, c, h, width


def _cell_fractions(geom, grid, window):
    """Polygon intersection in pixel coordinates. Build geometries only near the boundary."""
    from shapely import area, box, covers, intersection, intersects, prepare
    from shapely.affinity import affine_transform

    r, c, h, width = window
    inv = ~grid.transform
    polygon = affine_transform(geom, (inv.a, 0, 0, inv.e, inv.c, inv.f))
    prepare(polygon)
    fractions = np.zeros((h, width), dtype="float64")
    for iy in range(r, r + h, 128):
        top = min(r + h, iy + 128)
        for ix in range(c, c + width, 128):
            right = min(c + width, ix + 128)
            tile = box(ix, iy, right, top)
            if not intersects(polygon, tile):
                continue
            out = fractions[iy - r : top - r, ix - c : right - c]
            if covers(polygon, tile):
                out.fill(1)
                continue
            yy, xx = np.ogrid[iy:top, ix:right]
            cells = box(xx, yy, xx + 1, yy + 1)
            inside = covers(polygon, cells)
            out[inside] = 1
            edge = ~inside & intersects(polygon, cells)
            out[edge] = area(intersection(polygon, cells[edge])).clip(0, 1)
    return fractions


def _summarize(layers, weights, mask, corrected, support):
    dem, cover, pop = layers
    known = mask & np.isfinite(pop)
    classified = mask & np.isfinite(cover)
    water = cover == 80
    land = classified & ~water

    def area(sel):
        return float(np.sum(np.broadcast_to(weights, mask.shape), where=sel))

    def people(sel, values=pop):
        valid = known & sel
        if not valid.any():
            return None
        return float(np.sum(values * weights, where=valid))

    heights = dem[mask & np.isfinite(dem)]
    coverage = (
        area(known)
        if support is None
        else float(np.sum(weights * support, where=known))
    )
    total_area = area(mask)
    population_status = (
        "nodata"
        if not known.any()
        else "partial"
        if coverage < total_area * (1 - 1e-9)
        else "valid"
    )
    return {
        "pixels": int(mask.sum()),
        "area_km2": total_area,
        "land_km2": area(land),
        "water_km2": area(mask & water),
        "built_km2": area(mask & (cover == 50)),
        "unclassified_km2": area(mask & ~classified),
        "population_coverage_km2": coverage,
        "population_coverage_fraction": min(1.0, coverage / total_area),
        "population_status": population_status,
        "population_estimate": people(mask),
        "game_land_population": people(land, pop if corrected is None else corrected),
        "population_on_water": people(water),
        "population_unknown_cover": people(~classified),
        "elevation_min_m": float(heights.min()) if heights.size else None,
        "elevation_max_m": float(heights.max()) if heights.size else None,
    }


def _facilities(path, grid):
    w, s, e, n = grid.bounds
    points = []
    with Path(path).open(encoding="utf-8-sig", newline="") as f:
        rows = csv.DictReader(f)
        if not {"lon", "lat"}.issubset(rows.fieldnames or []):
            raise ValueError("Facilities CSV needs lon and lat columns")
        for row in rows:
            try:
                x, y = float(row["lon"]), float(row["lat"])
                if not (-180 <= x <= 180 and -90 <= y <= 90):
                    raise ValueError
            except (TypeError, ValueError) as exc:
                raise ValueError(
                    f"Invalid facility coordinates at line {rows.line_num}"
                ) from exc
            if w <= x < e and s < y <= n:
                points.append(
                    {
                        "lon": x,
                        "lat": y,
                        "category": (row.get("category") or "").strip() or "other",
                    }
                )
    return points


def _project_points(points, grid):
    if not points or grid.crs == "EPSG:4326":
        return points
    xs, ys = project(
        "EPSG:4326", grid.crs, [p["lon"] for p in points], [p["lat"] for p in points]
    )
    w, s, e, n = grid.extent
    return [
        dict(p, x=x, y=y)
        for p, x, y in zip(points, xs, ys)
        if w <= x < e and s < y <= n
    ]


def _inside(points, geom):
    if geom is None or not points:
        return points
    from shapely import intersects_xy

    inside = intersects_xy(
        geom,
        [p.get("x", p["lon"]) for p in points],
        [p.get("y", p["lat"]) for p in points],
    )
    return [p for p, keep in zip(points, inside) if keep]


def _report(
    grid,
    read,
    regions,
    places,
    facilities,
    area_weighted,
    union,
    corrected=None,
    radius=0,
    support=None,
):
    if facilities:
        points = _project_points(_facilities(facilities, grid), grid)
    weights = grid.spacing()[2]
    results = []
    if places:
        root = Path(__file__).resolve().parent.parent
        path = root / "geo_baker_pkg" / "data" / "global_cities.json"
        if not path.exists():
            path = root / "data" / "global_cities.json"
        entries = json.loads(path.read_text(encoding="utf8"))
        w, s, e, n = grid.bounds
        entries = [
            {"name": p["n"], "lon": p["lo"], "lat": p["la"]}
            for p in entries
            if w <= p["lo"] < e and s < p["la"] <= n
        ]
        entries = _project_points(entries, grid)
    zones = list(_zones(regions, grid))

    def summarize_zone(name, geom, clipped, window):
        r, c, h, width = window
        cell_areas = weights[r : r + h]
        if geom is None or not h or not width:
            mask = np.ones((h, width), dtype=bool)
        elif area_weighted:
            fractions = _cell_fractions(geom, grid, window)
            mask = fractions > 0
            cell_areas = cell_areas * fractions
        else:
            t = transform(Window(c, r, width, h), grid.transform)
            mask = geometry_mask([geom], (h, width), t, invert=True)
        row = {"name": name, "clipped": clipped}
        if mask.any():
            game = None if corrected is None else corrected[r : r + h, c : c + width]
            fraction = None if support is None else support[r : r + h, c : c + width]
            row.update(
                _summarize(read(r, c, h, width), cell_areas, mask, game, fraction)
            )
            row["status"] = "partial" if clipped else "ok"
        else:
            status = "no_covered_area" if area_weighted else "no_pixel_centers"
            row.update(status=status, pixels=0)
        if places:
            row["place_points"] = _inside(entries, geom)
            row["place_point_count"] = len(row["place_points"])
        if facilities:
            selected = _inside(points, geom)
            row["facility_count"] = len(selected)
            row["facilities_by_category"] = dict(
                Counter(p["category"] for p in selected)
            )
        return row

    for zone in zones:
        results.append(summarize_zone(*zone))
    summary = {}
    if union:
        from shapely import union_all

        geom = union_all([g for _, g, _, _ in zones])
        summary["union"] = summarize_zone(
            "union", geom, any(z[2] for z in zones), _zone_window(geom, grid)
        )
    boundary = (
        "fractional pixel overlap in grid CRS" if area_weighted else "pixel centers"
    )
    return {
        "bounds_wsen": grid.bounds,
        "resolution": grid.width
        if grid.width == grid.height
        else [grid.width, grid.height],
        "crs": grid.crs,
        "redistribute_pixels": radius,
        "population_coverage_basis": "fractional_source_support"
        if support is not None
        else "cells_with_observations",
        "method": f"{boundary}, grid cell areas; null means no valid observations",
        **summary,
        "regions": results,
    }


def stats(
    path,
    regions=None,
    places=False,
    facilities=None,
    *,
    area_weighted=False,
    union=False,
):
    if (area_weighted or union) and regions is None:
        raise ValueError("Area weighting and union require --regions")
    path = Path(path)
    if path.is_dir() and (path / "manifest.json").is_file():
        path = path / "map"
    radius = 0
    if path.is_dir():
        meta_path = path / "metadata.json"
        if meta_path.is_file():
            meta = json.loads(meta_path.read_text(encoding="utf8"))
            try:
                radius = meta["textures"]["population"].get("redistribute_pixels", 0)
            except (TypeError, KeyError, AttributeError) as exc:
                raise ValueError("Invalid map metadata") from exc
        path = path / "reference.tif"
    if path.suffix.lower() == ".gbk":
        with MapReader(path) as reader:
            return _report(
                reader.grid,
                reader.window,
                regions,
                places,
                facilities,
                area_weighted,
                union,
            )
    if not path.is_file():
        raise ValueError("Expected a local map, reference.tif or .gbk")
    with rasterio.open(path, driver="GTiff") as src:
        grid = reference_grid(src)
    data, _ = read_reference(path, grid)
    support_path = path.parent / POPULATION_SUPPORT
    support = (
        read_support(support_path, grid, data[2])
        if path.name == "reference.tif" and support_path.is_file()
        else None
    )
    # Apply before clipping: a source and its recipients can span two regions.
    corrected = game_density(grid, data[1], data[2], radius)[0] if radius else None
    return _report(
        grid,
        lambda r, c, h, w: data[:, r : r + h, c : c + w],
        regions,
        places,
        facilities,
        area_weighted,
        union,
        corrected,
        radius,
        support,
    )
