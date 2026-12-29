"""One north-up pixel grid for all layers. Coordinates always use x, y order."""

import math
from dataclasses import dataclass
from functools import cached_property

import numpy as np
from rasterio.transform import from_bounds, from_origin
from rasterio.warp import transform, transform_bounds

LAYERS = ("elevation_m", "worldcover", "density_per_km2")
CODES = {
    10: "trees",
    20: "shrub",
    30: "grass",
    40: "cropland",
    50: "built",
    60: "bare",
    70: "snow/ice",
    80: "permanent water",
    90: "wetland",
    95: "mangrove",
    100: "moss/lichen",
}


@dataclass(frozen=True)
class Grid:
    bounds: tuple
    size: int

    def __post_init__(self):
        w, s, e, n = self.bounds
        if not (-180 <= w < e <= 180 and -90 <= s < n <= 90):
            raise ValueError(
                "Expected west south east north in degrees. Split at the antimeridian."
            )
        if not isinstance(self.size, int) or not 2 <= self.size <= 4096:
            raise ValueError("Resolution must be between 2 and 4096.")

    @property
    def transform(self):
        return from_bounds(*self.bounds, self.size, self.size)

    crs = "EPSG:4326"

    @property
    def width(self):
        return self.size

    @property
    def height(self):
        return self.size

    @property
    def extent(self):
        return self.bounds

    def spacing(self):
        # Spherical approximation. Only used by derived game layers and diagnostics.
        radius = 6371008.8
        t = self.transform
        lat = np.radians(t.f + (np.arange(self.size) + 0.5) * t.e)
        step = math.radians(-t.e)
        dx = radius * math.radians(t.a) * np.cos(lat)
        area = dx * (2 * radius * math.sin(step / 2)) / 1e6
        return dx[:, None], step * radius, area[:, None]

    def tiles(self, step):
        w, s, e, n = self.bounds
        for y in range(math.floor(s / step) * step, math.ceil(n), step):
            for x in range(math.floor(w / step) * step, math.ceil(e), step):
                yield x, y


@dataclass(frozen=True)
class MetricGrid:
    """Square UTM pixels. bounds is the geographic envelope for source queries."""

    crs: str
    west: float
    north: float
    pixel: float
    width: int
    height: int

    tiles = Grid.tiles

    def __post_init__(self):
        if self.crs not in {
            f"EPSG:{base + i}" for base in (32600, 32700) for i in range(1, 61)
        }:
            raise ValueError("Expected WGS84 UTM projection")
        if not all(
            type(d) is int and 2 <= d <= 4096 for d in (self.width, self.height)
        ):
            raise ValueError("Each projected dimension must be 2–4096 pixels")
        if not all(
            type(x) in (int, float) and math.isfinite(x)
            for x in (self.pixel, self.west, self.north)
        ):
            raise ValueError("Expected finite projected coordinates and pixel size")
        if not 0 < self.pixel or max(self.width, self.height) * self.pixel > 500000:
            raise ValueError(
                "Use positive pixels and a local map up to 500 km per axis"
            )
        w, s, e, n = self.bounds
        if not (-180 <= w < e <= 180 and -80 <= s < n <= 84):
            raise ValueError(
                "Map must stay within UTM latitude limits and not cross the antimeridian"
            )

    @property
    def transform(self):
        return from_origin(self.west, self.north, self.pixel, self.pixel)

    @property
    def extent(self):
        return (
            self.west,
            self.north - self.pixel * self.height,
            self.west + self.pixel * self.width,
            self.north,
        )

    @cached_property
    def bounds(self):
        return transform_bounds(self.crs, "EPSG:4326", *self.extent, densify_pts=41)

    def spacing(self):
        dx = np.full((self.height, 1), self.pixel, dtype=float)
        return dx, self.pixel, dx * self.pixel / 1e6

    @classmethod
    def centered(cls, center, size_km, pixel):
        if (
            center is None
            or size_km is None
            or pixel is None
            or len(center) != 2
            or len(size_km) != 2
        ):
            raise ValueError(
                "Use --center LON LAT --size-km WIDTH HEIGHT --meters-per-pixel M together"
            )
        lon, lat = center
        if not (
            -180 <= lon < 180
            and -80 <= lat <= 84
            and math.isfinite(pixel)
            and pixel > 0
        ):
            raise ValueError("Invalid UTM center or pixel spacing")
        dims = []
        for km in size_km:
            count = km * 1000 / pixel
            if not math.isfinite(count) or not math.isclose(
                count, round(count), rel_tol=0, abs_tol=1e-7
            ):
                raise ValueError("Each size must be a whole number of pixels")
            dims.append(round(count))
        epsg = (32601 if lat >= 0 else 32701) + int((lon + 180) // 6)
        crs = f"EPSG:{epsg}"
        x, y = transform("EPSG:4326", crs, [lon], [lat])
        return cls(
            crs, x[0] - dims[0] * pixel / 2, y[0] + dims[1] * pixel / 2, pixel, *dims
        )


def reference_grid(ds):
    if ds.crs is None:
        raise ValueError("Missing reference CRS")
    if ds.crs.to_epsg() == 4326:
        return Grid(tuple(ds.bounds), ds.width)
    t = ds.transform
    return MetricGrid(str(ds.crs), t.c, t.f, t.a, ds.width, ds.height)


def validate(layers, grid):
    if layers.shape != (3, grid.height, grid.width):
        raise ValueError("Bad reference grid shape")
    for name, layer in zip(LAYERS, layers):
        if np.isinf(layer).any() or not np.isfinite(layer).any():
            raise ValueError(
                f"{name}: invalid or no coverage. Check bbox, CRS and nodata."
            )
    _, cover, pop = layers
    if np.any(pop < 0):
        raise ValueError("Negative density. Declare nodata on the input.")
    if not np.isin(cover[np.isfinite(cover)], list(CODES)).all():
        raise ValueError("Expected ESA WorldCover class codes (10–100).")
    if not np.any(np.isfinite(layers).all(axis=0)):
        raise ValueError("The three layers have no common coverage.")


def slopes(dem, land, dx, dy):
    # A slope is only defined where the full central difference stencil is on land.
    z = np.where(land, dem, np.nan)
    gx = (z[1:-1, 2:] - z[1:-1, :-2]) / (2 * dx[1:-1])
    gy = (z[2:, 1:-1] - z[:-2, 1:-1]) / (2 * dy)
    result = np.full(z.shape, np.nan, dtype="float32")
    result[1:-1, 1:-1] = np.degrees(np.arctan(np.hypot(gx, gy)))
    result[~np.isfinite(z)] = np.nan
    return result
