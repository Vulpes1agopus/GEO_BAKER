"""Read back the staged game assets and verify them against the reference."""

import json

import numpy as np
import rasterio
from PIL import Image

from .grid import reference_grid, slopes
from .population import POPULATION_SUPPORT, game_density, read_support
from .sources import digest, read_reference

TEXTURES = (
    "heightmap",
    "water",
    "population",
    "landcover",
    "urban",
    "slope",
    "validity",
    "preview",
)
FILES = {f"{stem}.png" for stem in TEXTURES} | {
    "reference.tif",
    "index.html",
    "quality.json",
    "metadata.json",
}


def check_textures(folder, layers, textures, grid):
    dem, classes, density = layers

    def pixels(name):
        with Image.open(folder / f"{name}.png") as image:
            data = np.asarray(image)
            # Older Pillow releases expose 16-bit grayscale PNGs as mode I.
            if image.mode == "I":
                data = data.astype("uint16")
            if data.shape[:2] != dem.shape or image.format != "PNG":
                raise ValueError(f"Invalid dimensions or encoding: {name}")
            if name == "preview":
                if image.mode != "RGB":
                    raise ValueError("Expected RGB preview")
            elif data.ndim != 2 or data.dtype.name != textures[name]["dtype"]:
                raise ValueError(f"Incorrect bit depth: {name}")
            return data

    def require(match, name):
        if not np.all(match):
            raise ValueError(f"Texture disagrees with reference: {name}")

    water = classes == 80
    land = np.isfinite(classes) & ~water
    require(pixels("water") == water * 255, "water")
    require(pixels("urban") == (classes == 50) * 255, "urban")
    require(pixels("landcover") == np.nan_to_num(classes), "landcover")
    bits = pixels("validity")
    for i, layer in enumerate(layers):
        require(((bits >> i) & 1) == np.isfinite(layer), "validity")
    valid = land & np.isfinite(dem)
    stencil = np.zeros_like(valid)
    stencil[1:-1, 1:-1] = (
        valid[1:-1, 1:-1]
        & valid[:-2, 1:-1]
        & valid[2:, 1:-1]
        & valid[1:-1, :-2]
        & valid[1:-1, 2:]
    )
    require((bits >> 3) == stencil, "slope validity")
    slope_texture = pixels("slope")
    require(slope_texture[~stencil] == 0, "slope outside land")
    dx, dy, _ = grid.spacing()
    expected_slope = slopes(dem, land, dx, dy)
    slope_step = 90 / 65535
    require(
        np.abs(slope_texture[stencil] * slope_step - expected_slope[stencil])
        <= 0.50001 * slope_step + 1e-12,
        "slope",
    )
    pixels("preview")
    h = textures["heightmap"]
    step = (h["max"] - h["min"]) / 65535
    height = pixels("heightmap")
    population = pixels("population")
    expected, _ = game_density(
        grid, classes, density, textures["population"].get("redistribute_pixels", 0)
    )
    p_step = textures["population"]["log_max"] / 65535
    # Bound peak memory on 4096² inputs, allowing floating point roundoff.
    for start in range(0, len(dem), 256):
        rows = slice(start, start + 256)
        valid = np.isfinite(dem[rows])
        diff = height[rows] * step + h["min"] - dem[rows]
        require(np.abs(diff[valid]) <= 0.50001 * step + 1e-9, "heightmap")
        require(height[rows][~valid] == 0, "heightmap nodata")
        keep = land[rows] & np.isfinite(density[rows])
        require(population[rows][~keep] == 0, "population outside land")
        target = np.log1p(expected[rows][keep].astype("float64"))
        diff = population[rows][keep] * p_step - target
        require(np.abs(diff) <= 0.50001 * p_step + 1e-12, "population")


def verify(folder):
    def read(name):
        return json.loads((folder / name).read_text(encoding="utf-8"))

    checksums = read("sha256.json")
    if not isinstance(checksums, dict) or set(checksums) not in (
        FILES,
        FILES | {POPULATION_SUPPORT},
    ):
        raise ValueError("Unexpected map file manifest")
    for name in sorted(checksums):
        if digest(folder / name) != checksums[name]:
            raise ValueError(f"Checksum mismatch: {name}")
    meta = read("metadata.json")
    try:
        support = meta.get("population_support")
        if support != (POPULATION_SUPPORT if POPULATION_SUPPORT in checksums else None):
            raise ValueError("Population support is missing from the map manifest")
        with rasterio.open(folder / "reference.tif", driver="GTiff") as ds:
            grid = reference_grid(ds)
        if (
            meta["height"] != grid.height
            or meta["width"] != grid.width
            or not np.allclose(meta["bbox_wsen"], grid.bounds, rtol=0, atol=1e-8)
            or not np.allclose(
                meta.get("grid_extent", grid.extent), grid.extent, rtol=0, atol=1e-8
            )
            or meta["crs"] != grid.crs
            or not np.allclose(
                meta["transform"], list(grid.transform)[:6], rtol=0, atol=1e-10
            )
        ):
            raise ValueError("Map extent disagrees with metadata")
        layers, _ = read_reference(folder / "reference.tif", grid)
        check_textures(folder, layers, meta["textures"], grid)
        if support:
            read_support(folder / support, grid, layers[2])
    except (KeyError, TypeError) as exc:
        raise ValueError("Invalid GeoBaker map metadata") from exc
