"""Derive game textures without mutating the reference bands."""

import json
from pathlib import Path
from tempfile import TemporaryDirectory

import numpy as np
from PIL import Image

from . import __version__
from .grid import CODES, LAYERS, slopes, validate
from .population import POPULATION_SUPPORT, game_density, write_support
from .sources import RESAMPLING, digest, save_reference
from .verify import check_textures
from .viewer import write_viewer

COLORS = {
    0: "#322e41",
    10: "#407759",
    20: "#879e68",
    30: "#adbd78",
    40: "#d9c485",
    50: "#e98661",
    60: "#b6a496",
    70: "#edf4fa",
    80: "#226486",
    90: "#65a99f",
    95: "#186e68",
    100: "#a99869",
}


def write_json(path, data):
    path.write_text(
        json.dumps(data, indent=2, ensure_ascii=False, allow_nan=False) + "\n",
        encoding="utf-8",
    )


def encode(values, low, high):
    if low == high:
        return np.zeros(values.shape, dtype="uint16")
    result = np.empty(values.shape, dtype="uint16")
    for start in range(0, len(values), 256):
        rows = slice(start, start + 256)
        norm = (values[rows].astype("float64") - low) / (high - low)
        result[rows] = np.rint(np.nan_to_num(norm, nan=0).clip(0, 1) * 65535).astype(
            "uint16"
        )
    return result


def preview(cover, dem, dx, dy):
    palette = np.zeros((256, 3), dtype="uint8")
    for code, color in COLORS.items():
        palette[code] = list(bytes.fromhex(color[1:]))
    # Northwest light. Use relief shading only for the preview.
    south, east = np.gradient(dem)
    x = (east / dx).astype("float32") * 1.6
    y = south / dy * 1.6
    shade = (0.42 * (x + y) + 0.82) / np.sqrt(1 + x * x + y * y)
    light = np.clip(0.51 + 0.64 * shade, 0.48, 1.25)
    light[(cover == 80) | (cover == 0) | ~np.isfinite(light)] = 1
    return (palette[cover] * light[:, :, None]).clip(0, 255).astype("uint8")


def derive(grid, layers, folder, redistribute_pixels=0):
    dem, classes, density = layers
    dx, dy, area = grid.spacing()
    cover = np.nan_to_num(classes).astype("uint8")
    water = cover == 80
    land = (cover != 0) & ~water
    pop, moved = game_density(grid, classes, density, redistribute_pixels)
    slope = slopes(dem, land, dx, dy)
    bits = (
        np.isfinite(dem).astype("uint8")
        + 2 * (cover != 0).astype("uint8")
        + 4 * np.isfinite(density).astype("uint8")
        + 8 * np.isfinite(slope).astype("uint8")
    )
    low, high = float(np.nanmin(dem)), float(np.nanmax(dem))
    limit = float(np.log1p(float(pop.max())))

    def save(name, pixels):
        Image.fromarray(pixels).save(folder / (name + ".png"))

    save("heightmap", encode(dem, low, high))
    save("landcover", cover)
    save("water", water.astype("uint8") * 255)
    encoded = encode(np.log1p(pop, dtype="float64"), 0, limit)
    save("population", encoded)
    decoded_total = sum(
        float(
            np.sum(
                np.expm1(encoded[i : i + 256].astype("float64") * (limit / 65535))
                * area[i : i + 256]
            )
        )
        for i in range(0, len(pop), 256)
    )
    del encoded
    save("urban", (cover == 50).astype("uint8") * 255)
    save("slope", encode(slope, 0, 90))
    save("validity", bits)
    save("preview", preview(cover, dem, dx, dy))
    encodings = {
        "heightmap": {
            "dtype": "uint16",
            "unit": "m",
            "min": low,
            "max": high,
            "decode": "min + (max - min) * pixel / 65535",
            "valid_bits": 1,
        },
        "population": {
            "dtype": "uint16",
            "unit": "people/km²",
            "log_max": limit,
            "decode": "expm1(log_max * pixel / 65535)",
            "valid_bits": 6,
            "policy": "equal people per valid land cell in square window"
            if redistribute_pixels
            else "mask water and unknown cover, no redistribution",
            "redistribute_pixels": redistribute_pixels,
        },
        "slope": {
            "dtype": "uint16",
            "unit": "degrees",
            "decode": "90 * pixel / 65535",
            "valid_bits": 8,
        },
        "water": {
            "dtype": "uint8",
            "true_value": 255,
            "class_code": 80,
            "valid_bits": 2,
        },
        "urban": {
            "dtype": "uint8",
            "true_value": 255,
            "class_code": 50,
            "valid_bits": 2,
        },
        "landcover": {"dtype": "uint8", "classes": CODES, "valid_bits": 2},
        "validity": {
            "dtype": "uint8",
            "bits": {"1": "height", "2": "cover", "4": "source density", "8": "slope"},
        },
        "preview": {"dtype": "RGB", "palette": COLORS, "hillshade": True},
    }

    def known_total(mask):
        valid = np.isfinite(density) & mask
        if not valid.any():
            return None
        return float(np.sum(density * area, where=valid))

    quality = {
        "pixels": int(dem.size),
        "missing": {k: int(np.isnan(a).sum()) for k, a in zip(LAYERS, layers)},
        "common_valid_pixels": int(np.count_nonzero((bits & 7) == 7)),
        "water_pixels": int(water.sum()),
        "slope_unavailable_pixels": int(np.isnan(slope).sum()),
        "positive_density_on_water_before": int(
            np.count_nonzero(water & (density > 0))
        ),
        "positive_density_on_water_after": int(np.count_nonzero(water & (pop > 0))),
        "aligned_population_estimate": {
            "method": "density times grid cell area, valid cells only, before PNG quantization",
            "known": known_total(True),
            "on_water": known_total(water),
            "unknown_cover": known_total(cover == 0),
            "game_land": float(np.sum(pop * area))
            if (land & np.isfinite(density)).any()
            else None,
            "redistributed_from_water": moved,
            "unallocated_water": max(0.0, (known_total(water) or 0.0) - moved),
        },
        "decoded_population_png_estimate": decoded_total,
        "max_height_quantization_error_m": (high - low) / 131070,
    }
    return encodings, quality


def build(
    grid,
    layers,
    sources,
    output,
    redistribute_pixels=0,
    *,
    population_support=None,
    population_balance=None,
):
    validate(layers, grid)
    if output.exists():
        raise FileExistsError(f"Choose a new output directory: {output}")
    output.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=output.parent, prefix=".geobaker-") as temp:
        folder = Path(temp) / "map"
        folder.mkdir()
        save_reference(folder / "reference.tif", grid, layers, sources)
        encodings, quality = derive(grid, layers, folder, redistribute_pixels)
        if population_support is not None:
            write_support(folder / POPULATION_SUPPORT, grid, population_support)
            quality["population_balance"] = population_balance
        write_json(folder / "quality.json", quality)
        dx, dy, _ = grid.spacing()
        metadata = {
            "version": __version__,
            "preset": "city-builder",
            "crs": grid.crs,
            "grid_extent": grid.extent,
            "bbox_wsen": grid.bounds,
            "width": grid.width,
            "height": grid.height,
            "transform": list(grid.transform)[:6],
            "origin": "northwest corner, pixel centers at +0.5",
            "pixel_m_at_center": [float(dx[grid.height // 2, 0]), dy],
            "reference_bands": LAYERS,
            "nodata": "NaN in reference.tif, check validity.png for textures",
            "resampling": [r.name for r in RESAMPLING],
            "sources": sources,
            "textures": encodings,
        }
        if population_support is not None:
            metadata["population_support"] = POPULATION_SUPPORT
            metadata["resampling"][2] = "conservative_source_area"
        write_json(folder / "metadata.json", metadata)
        check_textures(folder, layers, encodings, grid)

        write_viewer(folder, metadata, quality)
        write_json(
            folder / "sha256.json",
            {f.name: digest(f) for f in sorted(folder.iterdir())},
        )
        folder.rename(output)
    return quality
