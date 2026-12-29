"""Locked local inputs and verifiable regional releases."""

import hashlib
import json
import math
import os
import re
import shutil
from pathlib import Path
from tempfile import TemporaryDirectory

import numpy as np
import rasterio
from rasterio.windows import Window

from . import __version__
from .assets import build
from .block_codec import BLOCK
from .conservative import UNITS, allocate_population
from .grid import LAYERS, Grid, MetricGrid, reference_grid
from .pack import MapReader, pack
from .population import check_radius
from .sources import RESAMPLING, align, digest
from .verify import verify

RECIPE = "geobaker.recipe/1"
RELEASE = "geobaker.release/1"
INPUTS = ("dem", "landcover", "population")
UNITS_BY_INPUT = (("m",), ("worldcover",), UNITS)
SOURCE_FIELDS = {
    "path",
    "dataset",
    "version",
    "year",
    "unit",
    "sha256",
    "license",
    "attribution",
    "vertical_datum",
}
PACK_FIELDS = {"max_error", "target_bytes", "target_ratio", "strategy", "level"}


def _unique(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"Duplicate JSON key: {key}")
        result[key] = value
    return result


def _read(path):
    return json.loads(
        Path(path).read_text(encoding="utf-8-sig"), object_pairs_hook=_unique
    )


def _json_bytes(value):
    return (
        json.dumps(value, ensure_ascii=False, allow_nan=False, indent=2, sort_keys=True)
        + "\n"
    ).encode("utf8")


def _object(value, fields, name):
    if not isinstance(value, dict) or not value.keys() <= fields:
        raise ValueError(f"Invalid fields in {name}")
    return value


def _grid(value):
    fields = set(value) if isinstance(value, dict) else set()
    if fields in ({"bbox"}, {"bbox", "resolution"}):
        box = value["bbox"]
        if (
            not isinstance(box, list)
            or len(box) != 4
            or any(type(x) not in (float, int) for x in box)
        ):
            raise ValueError("bounds must be four numbers")
        return Grid(tuple(float(x) for x in box), value.get("resolution", 1024))
    if fields == {"center", "size_km", "meters_per_pixel"}:
        for key in ("center", "size_km"):
            if (
                not isinstance(value[key], list)
                or len(value[key]) != 2
                or any(type(x) not in (float, int) for x in value[key])
            ):
                raise ValueError(f"{key} must contain two numbers")
        if type(value["meters_per_pixel"]) not in (float, int):
            raise ValueError("meters_per_pixel must be a number")
        return MetricGrid.centered(
            value["center"], value["size_km"], value["meters_per_pixel"]
        )
    raise ValueError("Use bbox/resolution or center/size_km/meters_per_pixel in grid")


def _pack_settings(value):
    _object(value, PACK_FIELDS, "output.pack")
    for key, minimum, maximum in (
        ("max_error", 0, 1e6),
        ("target_ratio", 1, math.inf),
        ("level", 1, 19),
        ("target_bytes", 1, math.inf),
    ):
        if key not in value:
            continue
        item = value[key]
        accepted = (int,) if key in ("level", "target_bytes") else (int, float)
        if (
            type(item) not in accepted
            or not math.isfinite(item)
            or not minimum <= item <= maximum
        ):
            raise ValueError(f"Invalid output.pack.{key}")
    if "target_bytes" in value and "target_ratio" in value:
        raise ValueError("Use one package size constraint")
    if value.get("strategy", "adaptive") not in ("fixed", "fast", "adaptive", "joint"):
        raise ValueError("Unknown package strategy")


def _load(path, *, locked):
    doc = _object(_read(path), {"schema", "grid", "sources", "output"}, "recipe")
    if doc.get("schema") != RECIPE:
        raise ValueError(f"Expected recipe schema {RECIPE}")
    grid = _grid(doc.get("grid"))
    records = _object(doc.get("sources"), set(INPUTS), "sources")
    if records.keys() != set(INPUTS):
        raise ValueError("Recipe needs dem, landcover and population")
    output = _object(
        doc.get("output", {}), {"pack", "redistribute_pixels", "max_bytes"}, "output"
    )
    if output.get("pack") is not None:
        _pack_settings(output["pack"])
    check_radius(output.get("redistribute_pixels", 0))
    if "max_bytes" in output and (
        type(output["max_bytes"]) is not int or output["max_bytes"] <= 0
    ):
        raise ValueError("output.max_bytes must be a positive byte count")

    files = {}
    for name, units in zip(INPUTS, UNITS_BY_INPUT):
        entry = _object(records[name], SOURCE_FIELDS, f"sources.{name}")
        for key in ("path", "dataset", "version"):
            if not isinstance(entry.get(key), str) or not entry[key].strip():
                raise ValueError(f"Missing sources.{name}.{key}")
        for key in ("license", "attribution", "vertical_datum"):
            if entry.get(key) is not None and not isinstance(entry[key], str):
                raise ValueError(f"Invalid sources.{name}.{key}")
        if entry.get("year") is not None and (
            type(entry["year"]) is not int or not 1 <= entry["year"] <= 9999
        ):
            raise ValueError(f"Invalid sources.{name}.year")
        if entry.get("unit") not in units:
            raise ValueError(
                f"Unsupported unit for {name}. Expected one of {', '.join(units)}"
            )
        if locked and not (
            isinstance(entry.get("sha256"), str)
            and re.fullmatch("[0-9a-f]{64}", entry["sha256"])
        ):
            raise ValueError(f"Unpinned source {name}. Run geobaker lock first.")
        files[name] = (Path(path).resolve().parent / entry["path"]).resolve()
    return doc, grid, files


def _inventory(doc, files, *, verify_hashes):
    errors = []
    inventory = {}
    for name, path in files.items():
        if not path.is_file():
            errors.append(f"{name}: missing input {path}")
            continue
        size = path.stat().st_size
        sha = digest(path)
        if verify_hashes and sha != doc["sources"][name]["sha256"]:
            errors.append(f"{name}: SHA-256 mismatch")
            continue
        with rasterio.open(path, driver="GTiff") as src:
            if (
                not src.crs
                or src.count != 1
                or src.scales != (1.0,)
                or src.offsets != (0.0,)
            ):
                errors.append(
                    f"{name}: expected one georeferenced band with applied scale and offset"
                )
                continue
            if name == "population" and (
                src.transform.b
                or src.transform.d
                or src.transform.a <= 0
                or src.transform.e >= 0
            ):
                errors.append("population: expected a north-up source")
                continue
            inventory[name] = {
                "bytes": size,
                "sha256": sha,
                "crs": str(src.crs),
                "shape": [src.height, src.width],
                "pixel_size": list(src.res),
                "transform": list(src.transform)[:6],
                "dtype": src.dtypes[0],
                "nodata": src.nodata
                if src.nodata is None or math.isfinite(src.nodata)
                else str(src.nodata),
            }
    if errors:
        raise ValueError("Source preflight failed: " + " | ".join(errors))
    return inventory


def _local_env():
    return rasterio.Env(
        GDAL_DISABLE_READDIR_ON_OPEN="EMPTY_DIR",
        GDAL_PAM_ENABLED="NO",
        PROJ_NETWORK="OFF",
    )


def lock_recipe(path, output):
    """Bind local bytes, keeping relative paths portable from the output location."""
    doc, _, files = _load(path, locked=False)
    with _local_env():
        records = _inventory(doc, files, verify_hashes=False)
    base = Path(output).resolve().parent
    for name, file in files.items():
        try:
            stored = os.path.relpath(file, base)
        except ValueError:
            stored = str(file)  # Windows paths on two drives cannot be made relative.
        doc["sources"][name].update(
            path=Path(stored).as_posix(), sha256=records[name]["sha256"]
        )
    with Path(output).open("xb") as stream:
        stream.write(_json_bytes(doc))


def plan_recipe(path):
    doc, grid, files = _load(path, locked=True)
    with _local_env():
        inventory = _inventory(doc, files, verify_hashes=True)
    return {
        "schema": RECIPE,
        "network": "forbidden",
        "distribution": "local_only",
        "grid": {
            "crs": grid.crs,
            "bounds_wsen": grid.bounds,
            "extent": grid.extent,
            "width": grid.width,
            "height": grid.height,
        },
        "sources": inventory,
        "reference_float32_bytes": grid.width * grid.height * 12,
        "output": doc.get("output", {}),
    }


def _manifest(directory):
    return {
        file.relative_to(directory).as_posix(): {
            "bytes": file.stat().st_size,
            "sha256": digest(file),
        }
        for file in sorted(directory.rglob("*"))
        if file.is_file() and file != directory / "manifest.json"
    }


def _verify_pack(package, reference, error):
    with MapReader(package) as reader, rasterio.open(reference, driver="GTiff") as src:
        grid = reference_grid(src)
        if reader.grid != grid or reader.error != error:
            raise ValueError(
                "Release package disagrees with reference grid or height bound"
            )
        for row in range(0, grid.height, BLOCK):
            for col in range(0, grid.width, BLOCK):
                h, w = min(BLOCK, grid.height - row), min(BLOCK, grid.width - col)
                ref = src.read(window=Window(col, row, w, h))
                data = reader.window(row, col, h, w)
                valid = np.isfinite(ref[0])
                if (
                    not np.array_equal(ref[1:], data[1:], equal_nan=True)
                    or not np.array_equal(valid, np.isfinite(data[0]))
                    or np.any(
                        np.abs(ref[0][valid].astype("float64") - data[0][valid]) > error
                    )
                ):
                    raise ValueError(
                        f"Release package disagrees with reference at block {row},{col}"
                    )


def verify_release(path):
    directory = Path(path)
    mf = directory / "manifest.json"
    manifest = _read(mf)
    if (
        not isinstance(manifest, dict)
        or manifest.get("schema") != RELEASE
        or manifest.get("distribution") != "local_only"
    ):
        raise ValueError("Invalid regional release manifest")
    recipe = _object(
        manifest.get("recipe"),
        {"schema", "grid", "sources", "output"},
        "release recipe",
    )
    if recipe.get("schema") != RECIPE or hashlib.sha256(
        _json_bytes(recipe)
    ).hexdigest() != manifest.get("recipe_sha256"):
        raise ValueError("Release recipe checksum mismatch")
    settings = _object(
        recipe.get("output", {}),
        {"pack", "redistribute_pixels", "max_bytes"},
        "release output",
    )
    has_pack = (directory / "region.gbk").is_file()
    pack_settings = settings.get("pack")
    if has_pack != (pack_settings is not None):
        raise ValueError("Release package disagrees with the recipe")
    if pack_settings is not None:
        _pack_settings(pack_settings)
    if has_pack and manifest.get("pack_max_error_m") != pack_settings.get(
        "max_error", 0
    ):
        raise ValueError("Release height bound disagrees with the recipe")
    entries = _manifest(directory)
    if entries != manifest.get("files"):
        raise ValueError("Release file size or checksum mismatch")
    if sum(
        item["bytes"] for item in entries.values()
    ) + mf.stat().st_size != manifest.get("bytes"):
        raise ValueError("Release size disagrees with manifest")
    limit = manifest.get("max_bytes")
    if limit != settings.get("max_bytes"):
        raise ValueError("Release budget disagrees with the recipe")
    if limit is not None and (type(limit) is not int or limit < manifest["bytes"]):
        raise ValueError("Release exceeds its recorded byte budget")
    verify(directory / "map")
    if has_pack:
        error = manifest.get("pack_max_error_m")
        if (
            type(error) not in (int, float)
            or not math.isfinite(error)
            or not 0 <= error <= 1e6
        ):
            raise ValueError("Missing or invalid release height bound")
        _verify_pack(
            directory / "region.gbk", directory / "map" / "reference.tif", error
        )
    return manifest


def build_recipe(path, output):
    """Compile, verify and publish a new directory from a locked recipe."""
    doc, grid, files = _load(path, locked=True)
    target = Path(output)
    if target.exists() or target.is_symlink():
        raise FileExistsError(f"Output exists: {target}")
    settings = doc.get("output", {})
    with _local_env():
        inventory = _inventory(doc, files, verify_hashes=True)
        target.parent.mkdir(parents=True, exist_ok=True)
        with TemporaryDirectory(dir=target.parent, prefix=".geobaker-release-") as tmp:
            stage = Path(tmp) / "ready"
            stage.mkdir()
            layers = np.empty((3, grid.height, grid.width), dtype="float32")
            sources = []
            for index, (name, file) in enumerate(files.items()):
                snapshot = Path(tmp) / (name + ".tif")
                shutil.copyfile(file, snapshot)
                if digest(snapshot) != inventory[name]["sha256"]:
                    raise ValueError(f"{name}: source changed after preflight")
                entry = {k: v for k, v in doc["sources"][name].items() if k != "path"}
                entry.update(inventory[name], layer=LAYERS[index], file=file.name)
                with rasterio.open(snapshot, driver="GTiff") as src:
                    if name == "population":
                        layers[index], support, balance = allocate_population(
                            src, grid, entry["unit"]
                        )
                        entry.update(
                            input_unit=entry["unit"],
                            unit="people/km2",
                            population_balance=balance,
                            resampling="conservative_source_area",
                        )
                    else:
                        entry["resampling"] = RESAMPLING[index].name
                        layers[index] = align(src, grid, index)
                sources.append(entry)
            build(
                grid,
                layers,
                sources,
                stage / "map",
                settings.get("redistribute_pixels", 0),
                population_support=support,
                population_balance=balance,
            )
            del layers, support
            options = settings.get("pack")
            if options is not None:
                pack(stage / "map", stage / "region.gbk", **options)
            public_recipe = {
                **doc,
                "sources": {
                    name: {k: v for k, v in entry.items() if k != "path"}
                    for name, entry in doc["sources"].items()
                },
            }
            # Include the complete manifest in the release's byte budget.
            entries = _manifest(stage)
            payload_size = sum(entry["bytes"] for entry in entries.values())
            manifest = {
                "schema": RELEASE,
                "version": __version__,
                "distribution": "local_only",
                "recipe_sha256": hashlib.sha256(_json_bytes(public_recipe)).hexdigest(),
                "recipe": public_recipe,
                "files": entries,
                "bytes": payload_size,
                "max_bytes": settings.get("max_bytes"),
                "pack_max_error_m": options.get("max_error", 0)
                if options is not None
                else None,
                "software": {
                    "rasterio": rasterio.__version__,
                    "gdal": rasterio.__gdal_version__,
                },
            }
            while True:
                blob = _json_bytes(manifest)
                size = payload_size + len(blob)
                if size == manifest["bytes"]:
                    break
                manifest["bytes"] = size
            (stage / "manifest.json").write_bytes(blob)
            verify_release(stage)
            if target.exists() or target.is_symlink():
                raise FileExistsError(f"Output exists: {target}")
            stage.rename(target)
    return manifest
