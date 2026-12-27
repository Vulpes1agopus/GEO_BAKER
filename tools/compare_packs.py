"""Compare offline encoders on identical aligned reference.tif bands. No downloads."""

import argparse
import json
import tempfile
import time
from contextlib import ExitStack
from pathlib import Path

import numpy as np
import rasterio

from geobaker.grid import LAYERS, Grid, validate
from geobaker.pack import MapReader, write_pack
from geobaker.sources import read_reference


def metrics(data, decoded, error):
    if not np.array_equal(data[1:], decoded[1:], equal_nan=True):
        raise ValueError("Non-elevation layer changed")
    if not np.array_equal(np.isfinite(data), np.isfinite(decoded)):
        raise ValueError("Coverage changed")
    diff = (data[0].astype("float64") - decoded[0])[np.isfinite(data[0])]
    peak = float(np.abs(diff).max())
    if peak > error:
        raise ValueError(f"Height error {peak} > {error}")
    return {"peak_m": peak, "rmse_m": float(np.sqrt(np.mean(diff**2)))}


def tiffs(root, grid, layers, sources, error, codec, side):
    # One file per layer to allow independent dtypes and tolerances.
    paths = []
    for i, layer in enumerate(layers):
        path = root / f"{i}.tif"
        paths.append(path)
        array = np.nan_to_num(layer).astype("uint8") if i == 1 else layer
        opts = {"compress": "ZSTD", "zstd_level": 6, "predictor": 1 if i == 1 else 3}
        if i != 1 and (codec == "LERC_ZSTD" or (i == 0 and error)):
            opts = {
                "compress": "LERC_ZSTD",
                "max_z_error": error if i == 0 else 0,
                "zstd_level": 6,
            }
        nodata = 0 if i == 1 else np.nan
        scale = 1.0
        if codec == "INT_ZSTD" and i == 0:
            scale = error * 2
            valid = np.isfinite(layer)
            q = np.rint(layer[valid].astype("float64") / scale)
            dtype = "int16" if np.abs(q).max() < 32768 else "int32"
            if np.abs(q).max() > 2147483647:
                raise ValueError("Quantized elevation overflows int32")
            nodata = np.iinfo(dtype).min
            array = np.full(layer.shape, nodata, dtype=dtype)
            array[valid] = q
            opts = {"compress": "ZSTD", "zstd_level": 6, "predictor": 2}
        with rasterio.open(
            path,
            "w",
            driver="GTiff",
            crs="EPSG:4326",
            transform=grid.transform,
            count=1,
            width=grid.size,
            height=grid.size,
            dtype=array.dtype,
            tiled=True,
            nodata=nodata,
            blockxsize=side,
            blockysize=side,
            **opts,
        ) as ds:
            ds.set_band_description(1, LAYERS[i])
            ds.scales = (scale,)
            if i == 0:
                ds.update_tags(
                    geobaker_sources=json.dumps(sources, separators=(",", ":"))
                )
            ds.write(array, 1)
    return paths


def measure(reference, error, iterations):
    with rasterio.open(reference) as ds:
        grid = Grid(tuple(ds.bounds), ds.width)
    layers, sources = read_reference(reference, grid)
    if iterations < 1 or error < 0:
        raise ValueError("iterations >= 1 and error >= 0 required")
    results = []
    for mode, side in [
        ("ZSTD", 128),
        ("ZSTD", 256),
        ("LERC_ZSTD", 128),
        ("LERC_ZSTD", 256),
        *([("INT_ZSTD", 128), ("INT_ZSTD", 256)] if error else []),
        ("fixed", 128),
        ("fast", 128),
        ("adaptive", 128),
        ("joint", 128),
    ]:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "map.gbk"
            elapsed = []
            for _ in range(iterations):
                begin = time.perf_counter()
                if mode in ("fixed", "fast", "adaptive", "joint"):
                    report = write_pack(
                        grid, layers, sources, path, strategy=mode, max_error=error
                    )
                else:
                    paths = tiffs(Path(tmp), grid, layers, sources, error, mode, side)
                    report = {}
                elapsed.append(time.perf_counter() - begin)
                if path.exists() and len(elapsed) < iterations:
                    path.unlink()
            size = sum(p.stat().st_size for p in Path(tmp).iterdir())
            begin = time.perf_counter()
            if path.exists():
                with MapReader(path) as reader:
                    decoded = reader.read()
            else:
                with ExitStack() as stack:
                    datasets = [stack.enter_context(rasterio.open(p)) for p in paths]
                    decoded = np.empty_like(layers)
                    for i, ds in enumerate(datasets):
                        array = ds.read(1, out_dtype="float32", masked=True).filled(
                            np.nan
                        )
                        if ds.scales[0] != 1:
                            array = (array.astype("float64") * ds.scales[0]).astype(
                                "float32"
                            )
                        decoded[i] = array
                    validate(decoded, grid)
            read_s = time.perf_counter() - begin
            label = "LERC(height)+ZSTD" if mode == "ZSTD" and error else mode
            result = {
                "mode": label,
                "block": side,
                "bytes": size,
                "encode_s": float(np.median(elapsed)),
                "decode_s": read_s,
                **metrics(layers, decoded, error),
            }
            if report:
                result["transforms"] = report["transforms"]
            results.append(result)
            print(json.dumps(result), flush=True)
    return results


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("reference", type=Path)
    cli.add_argument("--max-error", type=float, default=0.0)
    cli.add_argument("--iterations", type=int, default=1)
    cli.add_argument("--json", type=Path)
    args = cli.parse_args()
    results = measure(args.reference, args.max_error, args.iterations)
    if args.json:
        with args.json.open("x", encoding="utf8") as dst:
            json.dump(results, dst, indent=2)
