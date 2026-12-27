"""One north-up pixel grid for all layers. Coordinates always use x, y order."""

import math
from dataclasses import dataclass

import numpy as np
from rasterio.transform import from_bounds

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


def validate(layers, grid):
    if layers.shape != (3, grid.size, grid.size):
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
