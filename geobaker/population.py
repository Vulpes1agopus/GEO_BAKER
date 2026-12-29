"""Local water-mask correction in people, independent of texture quantization."""

import numpy as np
import rasterio


def check_radius(radius):
    if type(radius) is not int or not 0 <= radius <= 4096:
        raise ValueError(
            "Redistribution radius must be an integer from 0 to 4096 pixels"
        )


def _box(values, radius):
    """Symmetric clipped square sums, linear time with bounded scratch space."""
    result = np.empty(values.shape, dtype=np.float64)
    for src, dst in ((values, result), (result.T, result.T)):
        n = src.shape[1]
        lo = np.maximum(np.arange(n) - radius, 0)
        hi = np.minimum(np.arange(n) + radius + 1, n)
        for i in range(0, len(src), 128):
            part = src[i : i + 128]
            acc = np.zeros((len(part), n + 1), dtype=np.float64)
            np.cumsum(part, axis=1, dtype=np.float64, out=acc[:, 1:])
            dst[i : i + 128] = acc[:, hi] - acc[:, lo]
    return result


def game_density(grid, classes, density, radius):
    """Every positive water cell splits equally among known land cells in reach."""
    check_radius(radius)
    water = classes == 80
    land = np.isfinite(classes) & ~water & np.isfinite(density)
    pop = np.where(land, density, 0)
    if not radius:
        return pop, 0.0
    area = grid.spacing()[2]
    shares = _box(land, radius)
    eligible = water & (density > 0) & (shares > 0)
    if not eligible.any():
        return pop, 0.0
    shares[~eligible] = 0
    np.divide(density, shares, out=shares, where=eligible)
    shares *= area
    additions = _box(shares, radius)
    del shares
    additions[~land] = 0
    moved = float(np.sum(density * area, where=eligible))
    if not np.isclose(additions.sum(), moved, rtol=1e-9, atol=1e-8):
        raise ValueError("Water redistribution lost population")
    additions /= area
    additions += pop
    return additions, moved


POPULATION_SUPPORT = "population-support.tif"


def write_support(path, grid, coverage):
    with rasterio.open(
        path,
        "w",
        driver="GTiff",
        count=1,
        width=grid.width,
        height=grid.height,
        crs=grid.crs,
        transform=grid.transform,
        dtype="float32",
        tiled=True,
        compress="deflate",
    ) as dst:
        dst.set_band_description(1, "population_valid_fraction")
        dst.write(coverage, 1)


def read_support(path, grid, density):
    with rasterio.open(path, driver="GTiff") as src:
        if (
            src.crs != rasterio.crs.CRS.from_string(grid.crs)
            or src.shape != (grid.height, grid.width)
            or src.descriptions != ("population_valid_fraction",)
            or not src.transform.almost_equals(grid.transform, precision=1e-10)
        ):
            raise ValueError("Population support disagrees with the map grid")
        data = src.read(1)
    if not (
        np.isfinite(data).all()
        and np.all((data >= 0) & (data <= 1))
        and np.array_equal(data > 0, np.isfinite(density))
    ):
        raise ValueError("Invalid population support fractions")
    return data
