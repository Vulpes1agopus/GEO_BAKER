"""Command line interface for the asset compiler."""

import argparse
import json
import sqlite3
import sys
from pathlib import Path

import numpy as np
import rasterio
import requests

from . import __version__
from .assets import build
from .compiler import compile_map
from .grid import Grid
from .pack import MapReader, pack, write_pack
from .verify import verify


def demo(size):
    """Small deterministic fictional coastal valley with a high lake and missing data."""
    grid = Grid((7.0, 46.0, 7.4, 46.3), size)
    y, x = np.mgrid[:size, :size] / (size - 1)
    coast = 0.17 + 0.07 * np.sin(9 * x) + 0.03 * np.cos(18 * x)
    river = x - 0.51 - 0.08 * np.sin(y * 9)
    lake = ((x - 0.44) / 0.09) ** 2 + ((y - 0.66) / 0.055) ** 2 < 1
    sea = y < coast
    h = (y - coast) * (
        145 + 590 * (np.sin(6 * x + 1) ** 2) + 60 * np.sin(14 * x + 7 * y)
    )
    h[sea], h[lake] = 0, 160
    pop = 5000 * np.exp(-((x - 0.49) ** 2 + (y - 0.32) ** 2) / 0.01)
    cover = np.where(h > 210, 10, 30)
    cover[pop > 900] = 50
    cover[sea | lake | (abs(river) < 0.012)] = 80
    bands = np.array([h, cover, pop], dtype="float32")
    bands[2, : max(1, size // 30), : max(1, size // 30)] = np.nan
    return grid, bands, [{"dataset": "Fictional valley, synthetic test data"}]


def codec_options(p):
    p.add_argument(
        "--max-error",
        type=float,
        default=None,
        metavar="METRES",
        help="Maximum elevation error; default is lossless",
    )
    limit = p.add_mutually_exclusive_group()
    limit.add_argument(
        "--target-bytes", type=int, help="Hard limit for the entire package"
    )
    limit.add_argument(
        "--target-ratio",
        type=float,
        help="Minimum ratio relative to three uncompressed float32 bands",
    )
    p.add_argument(
        "--strategy",
        choices=("fixed", "fast", "adaptive", "joint"),
        help="Default: adaptive",
    )
    p.add_argument("--level", type=int, help="Zstd level 1 to 19 (default 6)")


def parser():
    cli = argparse.ArgumentParser(
        prog="geobaker", description="Bake game maps from georeferenced rasters"
    )
    cli.add_argument("--version", action="version", version=__version__)
    sub = cli.add_subparsers(dest="command", required=True)
    check = sub.add_parser(
        "verify", help="Verify a map directory or .gbk without accessing the network"
    )
    check.add_argument("folder", type=Path)
    compress = sub.add_parser(
        "pack", help="Pack a local GeoBaker reference or map folder"
    )
    compress.add_argument("reference", type=Path)
    compress.add_argument("-o", "--output", type=Path, required=True)
    codec_options(compress)
    extract = sub.add_parser("unpack", help="Decode to a reference GeoTIFF")
    extract.add_argument("file", type=Path)
    extract.add_argument("-o", "--output", type=Path, required=True)
    query = sub.add_parser("sample", help="Read one lon/lat point from a package")
    query.add_argument("file", type=Path)
    query.add_argument("lon", type=float)
    query.add_argument("lat", type=float)
    for cmd in ("demo", "build"):
        p = sub.add_parser(
            cmd,
            help="Offline synthetic example"
            if cmd == "demo"
            else "Public data by default, or supply all three local GeoTIFFs",
        )
        p.add_argument("-o", "--output", type=Path)
        p.add_argument("--format", choices=("assets", "pack"), default="assets")
        codec_options(p)
        p.add_argument(
            "--resolution",
            type=int,
            default=1024,
            help="square side in pixels (2–4096)",
        )
        p.add_argument("--preset", choices=["city-builder"], default="city-builder")
        if cmd == "build":
            p.add_argument(
                "--bbox",
                nargs=4,
                type=float,
                required=True,
                metavar=("WEST", "SOUTH", "EAST", "NORTH"),
            )
            p.add_argument("--dem", type=Path, help="surface elevation in metres")
            p.add_argument("--landcover", type=Path, help="ESA WorldCover codes")
            p.add_argument(
                "--population", type=Path, help="density in people per km², not counts"
            )
            p.add_argument(
                "--reference",
                type=Path,
                help="reuse a reference.tif or .gbk on its original grid",
            )
            p.add_argument("--cache", type=Path, help="Default: ~/.cache/geobaker")
            p.add_argument(
                "--offline", action="store_true", help="never download missing inputs"
            )
    return cli


def main(argv=None):
    cli = parser()
    args = cli.parse_args(argv)
    try:
        if args.command == "verify":
            if args.folder.is_file():
                with MapReader(args.folder) as reader:
                    reader.read()
                print("GBK1 directory, checksums and layer values verified.")
            else:
                verify(args.folder)
                print("Checksums and game textures verified.")
            return 0
        if args.command in ("sample", "unpack"):
            with MapReader(args.file) as reader:
                if args.command == "sample":
                    print(
                        json.dumps(reader.sample(args.lon, args.lat), allow_nan=False)
                    )
                else:
                    reader.unpack(args.output)
            return 0
        params = vars(args).copy()
        params.pop("command")
        fmt = params.pop("format", "pack")
        options = {}
        for key in ("max_error", "target_bytes", "target_ratio", "strategy", "level"):
            value = params.pop(key)
            if value is not None:
                options[key] = value
        if fmt == "assets" and options:
            cli.error("Compression options require --format pack")
        output = args.output or Path(
            "GeoBaker-map.gbk" if fmt == "pack" else "GeoBaker-map"
        )
        params["output"] = output
        if args.command == "pack":
            report = pack(args.reference, output, **options)
        elif args.command == "demo":
            inputs = demo(args.resolution)
            report = (
                write_pack(*inputs, output, **options)
                if fmt == "pack"
                else build(*inputs, output)
            )
        else:
            report = compile_map(
                **params, pack_options=options if fmt == "pack" else None
            )
        if fmt == "pack":
            print(json.dumps(report, indent=2))
            return 0
    except (
        sqlite3.Error,
        ValueError,
        OSError,
        rasterio.errors.RasterioError,
        requests.RequestException,
    ) as e:
        cli.exit(1, f"geobaker: {e}\n")
    print(f"Map: {(output / 'index.html').resolve()}")
    print(
        f"Common coverage: {report['common_valid_pixels'] / report['pixels']:.1%}. "
        f"Masked positive density on {report['positive_density_on_water_before']} water pixels."
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
