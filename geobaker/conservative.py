"""Conservative population allocation from a local raster with known units."""

import math

import numpy as np
from rasterio.crs import CRS
from rasterio.warp import transform, transform_bounds
from rasterio.windows import Window

UNITS = ("people/cell", "people/km2", "people/ha")
EARTH_RADIUS_KM = 6371.0088
MAX_INPUT_CELLS = 8_000_000
SUBDIVISIONS = 4


def _measure(crs, x, y):
    """East/south coordinates in an area space. Areas are in km²."""
    x, y = np.asarray(x, dtype="float64"), np.asarray(y, dtype="float64")
    if crs == CRS.from_epsg(4326):
        return EARTH_RADIUS_KM * np.deg2rad(x), -EARTH_RADIUS_KM * np.sin(np.deg2rad(y))
    if not crs.is_projected:
        raise ValueError("Conservative population requires WGS84 or a projected CRS")
    km = crs.linear_units_factor[1] / 1000
    return x * km, -y * km


def _window(ds, grid):
    bounds = transform_bounds(grid.crs, ds.crs, *grid.extent, densify_pts=85)
    if not np.isfinite(bounds).all() or bounds[0] >= bounds[2]:
        raise ValueError("Population footprint crosses a projection discontinuity")
    window = ds.window(*bounds)
    left = max(0, math.floor(window.col_off) - 1)
    top = max(0, math.floor(window.row_off) - 1)
    right = min(ds.width, math.ceil(window.col_off + window.width) + 1)
    bottom = min(ds.height, math.ceil(window.row_off + window.height) + 1)
    if left >= right or top >= bottom:
        raise ValueError("No population source coverage")
    if (right - left) * (bottom - top) > MAX_INPUT_CELLS:
        raise ValueError("Population source window is too large. Use a smaller region.")
    return Window(left, top, right - left, bottom - top)


def _edges(crs, t, width, height):
    return _measure(
        crs, t.c + t.a * np.arange(width + 1), t.f + t.e * np.arange(height + 1)
    )


def _integrate(values, edges, bounds):
    """Integrate a piecewise constant function along its last axis."""
    clipped = np.clip(bounds, edges[0], edges[-1])
    i = np.searchsorted(edges, clipped, side="right").clip(1, len(edges) - 1) - 1
    total = np.empty((*values.shape[:-1], len(edges)), dtype="float64")
    total[..., 0] = 0
    np.cumsum(values * np.diff(edges), axis=-1, out=total[..., 1:])
    limits = total[..., i] + values[..., i] * (clipped - edges[i])
    return np.maximum(0, np.diff(limits))


def _same_grid(source_density, valid, x, y, output_x, output_y):
    def integrate(values, target_x, target_y):
        return _integrate(_integrate(values, x, target_x).T, y, target_y).T

    mass = integrate(source_density, output_x, output_y)
    support = integrate(valid, output_x, output_y)
    footprint_x = output_x[[0, -1]]
    footprint_y = output_y[[0, -1]]
    expected = float(integrate(source_density, footprint_x, footprint_y)[0, 0])
    return mass, support, expected


def _projected_points(cols, rows, grid, crs):
    t = grid.transform
    x, y = transform(
        grid.crs,
        crs,
        (t.c + cols.ravel() * t.a).tolist(),
        (t.f + rows.ravel() * t.e).tolist(),
    )
    ea, north = _measure(crs, x, y)
    points = np.stack([ea, north], axis=-1).reshape((*cols.shape, 2))
    if not np.isfinite(points).all():
        raise ValueError("Population footprint has invalid projected coordinates")
    return points


def _polygons(grid, crs, row, col, rows, cols):
    from shapely import polygons

    yc, xc = np.mgrid[row : row + rows, col : col + cols]
    steps = np.arange(SUBDIVISIONS) / SUBDIVISIONS
    # Sample shared edges at the same positions in both adjacent cells.
    u = np.r_[steps, np.ones_like(steps), 1 - steps, np.zeros_like(steps)]
    v = np.r_[np.zeros_like(steps), steps, np.ones_like(steps), 1 - steps]
    return polygons(
        _projected_points(xc[..., None] + u, yc[..., None] + v, grid, crs)
    ).ravel()


def _footprint(grid, crs):
    from shapely import Polygon

    w, h = grid.width, grid.height
    xx = np.arange(w * SUBDIVISIONS) / SUBDIVISIONS
    yy = np.arange(h * SUBDIVISIONS) / SUBDIVISIONS
    x = np.r_[xx, np.full_like(yy, w), w - xx, np.zeros_like(yy)]
    y = np.r_[np.zeros_like(xx), yy, np.full_like(xx, h), h - yy]
    return Polygon(_projected_points(x, y, grid, crs))


def _overlaps(polygons, x, y, density, valid):
    from shapely import area, bounds, box, covers, intersection, is_valid, prepare

    if not is_valid(polygons).all():
        raise ValueError("Population footprint folds in the source projection")
    west, north, east, south = bounds(polygons).T
    x0 = (np.searchsorted(x, west, side="right") - 1).clip(0, len(x) - 1)
    x1 = np.searchsorted(x, east, side="left").clip(0, len(x) - 1)
    y0 = (np.searchsorted(y, north, side="right") - 1).clip(0, len(y) - 1)
    y1 = np.searchsorted(y, south, side="left").clip(0, len(y) - 1)
    cols = x1 - x0
    stop = np.cumsum(cols * (y1 - y0))
    start = np.r_[0, stop[:-1]]
    mass = np.zeros(len(polygons), dtype="float64")
    support = np.zeros_like(mass)
    prepare(polygons)
    for begin in range(0, int(stop[-1]), 65536):
        pair = np.arange(begin, min(begin + 65536, stop[-1]))
        idx = np.searchsorted(stop, pair, side="right")
        dy, dx = np.divmod(pair - start[idx], cols[idx])
        iy, ix = y0[idx] + dy, x0[idx] + dx
        keep = valid[iy, ix]
        iy, ix, idx = iy[keep], ix[keep], idx[keep]
        cells = box(x[ix], y[iy], x[ix + 1], y[iy + 1])
        inside = covers(polygons[idx], cells)
        overlap = (x[ix + 1] - x[ix]) * (y[iy + 1] - y[iy])
        overlap[~inside] = area(intersection(polygons[idx[~inside]], cells[~inside]))
        mass += np.bincount(
            idx, weights=overlap * density[iy, ix], minlength=len(polygons)
        )
        support += np.bincount(idx, weights=overlap, minlength=len(polygons))
    return mass, support


def _reprojected(source_density, valid, x, y, grid, crs):
    from shapely import area

    mass = np.zeros((grid.height, grid.width), dtype="float64")
    support = np.zeros_like(mass)
    fraction = np.zeros_like(mass)
    for r in range(0, grid.height, 32):
        for c in range(0, grid.width, 32):
            h, w = min(32, grid.height - r), min(32, grid.width - c)
            polys = _polygons(grid, crs, r, c, h, w)
            n, km2 = _overlaps(polys, x, y, source_density, valid)
            polygon_area = area(polys)
            if np.any(~np.isfinite(polygon_area) | (polygon_area <= 0)):
                raise ValueError("Invalid projected population pixel area")
            mass[r : r + h, c : c + w] = n.reshape(h, w)
            support[r : r + h, c : c + w] = km2.reshape(h, w)
            fraction[r : r + h, c : c + w] = (km2 / polygon_area).reshape(h, w)
    footprint = np.array([_footprint(grid, crs)], dtype=object)
    expected = float(_overlaps(footprint, x, y, source_density, valid)[0][0])
    return mass, support, fraction, expected


def allocate_population(ds, grid, unit):
    """Return aligned density, valid support fraction and a population balance."""
    t = ds.transform
    if unit not in UNITS:
        raise ValueError(f"Unknown population unit: {unit}")
    if (
        ds.count != 1
        or not ds.crs
        or ds.driver != "GTiff"
        or t.b
        or t.d
        or t.a <= 0
        or t.e >= 0
        or ds.scales != (1.0,)
        or ds.offsets != (0.0,)
    ):
        raise ValueError(
            "Conservative population needs a north-up single-band GeoTIFF with applied scale/offset"
        )
    if ds.crs == CRS.from_epsg(4326):
        w, s, e, n = ds.bounds
        if not (-180 <= w < e <= 180 and -90 <= s < n <= 90):
            raise ValueError("Population input must be within unwrapped WGS84 bounds")
    win = _window(ds, grid)
    raw = ds.read(1, window=win, masked=True, out_dtype="float64").filled(np.nan)
    if np.any(raw < 0) or np.isinf(raw).any():
        raise ValueError("Population source contains negative or infinite values")
    x, y = _edges(ds.crs, ds.window_transform(win), raw.shape[1], raw.shape[0])
    pixel_area = np.diff(y)[:, None] * np.diff(x)
    if not np.isfinite(pixel_area).all() or np.any(pixel_area <= 0):
        raise ValueError("Invalid population source cell area")
    valid = np.isfinite(raw)
    density = np.where(valid, raw, 0)
    if unit == "people/cell":
        density /= pixel_area
    elif unit == "people/ha":
        density *= 100
    input_people = float(np.sum(density * pixel_area))
    target_area = grid.spacing()[2]
    same = ds.crs == CRS.from_string(grid.crs)
    if same:
        dest_x, dest_y = _edges(ds.crs, grid.transform, grid.width, grid.height)
        mass, support, expected = _same_grid(density, valid, x, y, dest_x, dest_y)
        fraction = support / (np.diff(dest_y)[:, None] * np.diff(dest_x))
    else:
        mass, support, fraction, expected = _reprojected(
            density, valid, x, y, grid, ds.crs
        )
    if not (support > 0).any():
        raise ValueError("No valid population support in the target")
    result = np.where(support > 0, mass / target_area, np.nan).astype("float32")
    written = float(np.nansum(result * target_area))
    residual = written - expected
    if not math.isfinite(written) or abs(residual) > max(0.001, abs(expected) * 2e-6):
        raise ValueError(
            f"Conservative population balance failed by {residual:.6f} people"
        )
    coverage = fraction.clip(0, 1).astype("float32")
    return (
        result,
        coverage,
        {
            "method": "uniform density by source area, area overlap in source CRS",
            "source_area_model": "spherical WGS84 cell area"
            if ds.crs == CRS.from_epsg(4326)
            else "source projection plane",
            "geometric_edge_subdivisions": 1 if same else SUBDIVISIONS,
            "input_unit": unit,
            "source_window_people": input_people,
            "outside_target_in_source_window_people": max(0.0, input_people - expected),
            "expected_inside_population": expected,
            "output_population": written,
            "roundoff_and_geometry_residual_people": residual,
            "target_cells_with_partial_population_support": int(
                ((coverage > 0) & (coverage < 1 - 1e-6)).sum()
            ),
        },
    )
