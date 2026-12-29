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
from .sources import DEM_SOURCES, LOCAL_POP, POP_SERVICES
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
    report = sub.add_parser(
        "stats", help="Summarize a map or individual WGS84 polygons offline"
    )
    report.add_argument("map", type=Path)
    report.add_argument("--regions", type=Path, help="GeoJSON polygon boundaries")
    report.add_argument(
        "--places",
        action="store_true",
        help="Include legacy gazetteer points, not a city census",
    )
    report.add_argument(
        "-o", "--output", type=Path, help="Write a new JSON file instead of stdout"
    )
    report.add_argument(
        "--facilities", type=Path, help="Local CSV with lon, lat and optional category"
    )
    report.add_argument(
        "--area-weighted", action="store_true", help="Count fractional pixel overlaps"
    )
    report.add_argument(
        "--union",
        action="store_true",
        help="Also summarize the dissolved set of regions",
    )
    route = sub.add_parser(
        "profile", help="Sample a WGS84 GeoJSON line over a local map"
    )
    route.add_argument("map", type=Path)
    route.add_argument("line", type=Path)
    route.add_argument("--step-m", type=float, required=True)
    route.add_argument(
        "-o", "--output", type=Path, help="Write a new JSON file instead of stdout"
    )
    for name, help_text in (
        ("lock", "Pin the local files in a regional build recipe"),
        ("plan", "Validate a locked recipe without networking or writing files"),
        ("build-recipe", "Build and verify a local release from a locked recipe"),
    ):
        command = sub.add_parser(name, help=help_text)
        command.add_argument("recipe", type=Path)
        if name != "plan":
            command.add_argument("-o", "--output", type=Path, required=True)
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
            default=1024 if cmd == "demo" else None,
            help="square side in pixels (2–4096)",
        )
        p.add_argument("--preset", choices=["city-builder"], default="city-builder")
        if cmd == "build":
            loc = p.add_mutually_exclusive_group(required=True)
            loc.add_argument("--center", nargs=2, type=float, metavar=("LON", "LAT"))
            p.add_argument(
                "--size-km", nargs=2, type=float, metavar=("WIDTH", "HEIGHT")
            )
            p.add_argument("--meters-per-pixel", type=float)
            loc.add_argument(
                "--bbox",
                nargs=4,
                type=float,
                metavar=("WEST", "SOUTH", "EAST", "NORTH"),
            )
            p.add_argument(
                "--dem-source",
                choices=DEM_SOURCES,
                help="Online elevation (default glo30)",
            )
            p.add_argument(
                "--cover-year",
                type=int,
                choices=(2020, 2021),
                help="WorldCover edition (default 2021)",
            )
            p.add_argument(
                "--population-source",
                choices=(*POP_SERVICES, *LOCAL_POP),
                help="WorldPop service (default worldpop-1km) or local product requiring --population",
            )
            p.add_argument(
                "--population-year",
                type=int,
                help="WorldPop year 2000-2020 (default 2020)",
            )
            p.add_argument(
                "--redistribute-pixels",
                type=int,
                default=0,
                metavar="R",
                help="Split water population among valid land cells within a square radius R (asset builds only)",
            )
            p.add_argument("--dem", type=Path, help="surface elevation in metres")
            p.add_argument("--landcover", type=Path, help="ESA WorldCover codes")
            p.add_argument(
                "--population",
                type=Path,
                help="local GeoTIFF, people/km² unless a local product is selected",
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
        if args.command in ("stats", "profile"):
            if args.command == "stats":
                from .stats import stats

                result = stats(
                    args.map,
                    args.regions,
                    args.places,
                    args.facilities,
                    area_weighted=args.area_weighted,
                    union=args.union,
                )
            else:
                from .profile import profile

                result = profile(args.map, args.line, args.step_m)
            payload = json.dumps(
                result, ensure_ascii=args.output is None, allow_nan=False, indent=2
            )
            if args.output:
                with args.output.open("x", encoding="utf8") as f:
                    print(payload, file=f)
            else:
                print(payload)
            return 0
        if args.command in ("lock", "plan", "build-recipe"):
            from .recipe import build_recipe, lock_recipe, plan_recipe

            if args.command == "lock":
                lock_recipe(args.recipe, args.output)
                print(f"Locked recipe: {args.output}")
            elif args.command == "plan":
                print(json.dumps(plan_recipe(args.recipe), indent=2, allow_nan=False))
            else:
                manifest = build_recipe(args.recipe, args.output)
                print(
                    f"Regional release verified: {args.output} ({manifest['bytes']} bytes)"
                )
            return 0
        if args.command == "verify":
            if args.folder.is_file():
                with MapReader(args.folder) as reader:
                    reader.read()
                print(
                    f"{reader.version} directory, checksums and layer values verified."
                )
            elif (args.folder / "manifest.json").is_file():
                from .recipe import verify_release

                verify_release(args.folder)
                print("Regional release, package and game textures verified.")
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
    if getattr(args, "redistribute_pixels", 0):
        totals = report["aligned_population_estimate"]
        print(
            f"Estimated population moved from water: {totals['redistributed_from_water']:.2f}, unallocated: {totals['unallocated_water']:.2f}"
        )
    print(f"Map: {(output / 'index.html').resolve()}")
    print(
        f"Common coverage: {report['common_valid_pixels'] / report['pixels']:.1%}. "
        f"Masked positive density on {report['positive_density_on_water_before']} water pixels."
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
