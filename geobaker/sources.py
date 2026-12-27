"""Clip and align local GeoTIFFs or public rasters. Cache only validated results."""

import hashlib
import json
import math
import sqlite3
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory

import numpy as np
import rasterio
import requests
from rasterio.enums import Resampling
from rasterio.vrt import WarpedVRT

from .grid import LAYERS, validate

POP_URL = (
    "https://worldpop.arcgis.com/arcgis/rest/services/"
    "WorldPop_Population_Density_1km/ImageServer/exportImage"
)
EDITION = "GLO30+ESA2021v200+WorldPop2020/grid-v1"
RESAMPLING = (Resampling.bilinear, Resampling.nearest, Resampling.average)


def digest(path):
    h = hashlib.sha256()
    with path.open("rb") as stream:
        for part in iter(lambda: stream.read(1 << 20), b""):
            h.update(part)
    return h.hexdigest()


def save_reference(path, grid, layers, sources):
    with rasterio.open(
        path,
        "w",
        driver="GTiff",
        crs="EPSG:4326",
        transform=grid.transform,
        width=grid.size,
        height=grid.size,
        count=3,
        dtype="float32",
        nodata=np.nan,
        tiled=True,
        compress="deflate",
        predictor=3,
        BIGTIFF="IF_SAFER",
    ) as dst:
        dst.descriptions = LAYERS
        dst.update_tags(geobaker_sources=json.dumps(sources, ensure_ascii=True))
        dst.write(layers)


def read_reference(path, grid):
    with rasterio.open(path, driver="GTiff") as ds:
        if (
            ds.crs != rasterio.crs.CRS.from_epsg(4326)
            or not ds.transform.almost_equals(grid.transform, precision=1e-10)
            or ds.shape != (grid.size, grid.size)
            or ds.descriptions != LAYERS
        ):
            raise ValueError("Unexpected GeoBaker reference grid")
        sources = json.loads(ds.tags().get("geobaker_sources", "[]"))
        layers = ds.read(out_dtype="float32", masked=True).filled(np.nan)
    validate(layers, grid)
    return layers, sources


def align(ds, grid, index):
    if ds.count != 1 or not ds.crs or ds.driver != "GTiff":
        raise ValueError(
            f"{LAYERS[index]} requires a georeferenced, single-band GeoTIFF"
        )
    if ds.scales != (1.0,) or ds.offsets != (0.0,):
        raise ValueError("Apply scale and offset before importing this raster")
    with WarpedVRT(
        ds,
        crs="EPSG:4326",
        transform=grid.transform,
        width=grid.size,
        height=grid.size,
        dtype="float32",
        nodata=np.nan,
        resampling=RESAMPLING[index],
    ) as vrt:
        data = vrt.read(1, masked=True).filled(np.nan)
    if index == 1:
        data[data == 0] = np.nan
    return data


def local(grid, paths):
    layers = np.empty((3, grid.size, grid.size), dtype="float32")
    sources = []
    with rasterio.Env(GDAL_DISABLE_READDIR_ON_OPEN="TRUE", PROJ_NETWORK="OFF"):
        for i, path in enumerate(paths):
            if not path.is_file():
                raise ValueError(f"Missing local input: {path}")
            with rasterio.open(path, driver="GTiff") as ds:
                layers[i] = align(ds, grid, i)
                sources.append(
                    {
                        "layer": LAYERS[i],
                        "file": path.name,
                        "sha256": digest(path),
                        "crs": str(ds.crs),
                        "pixel_size": ds.res,
                        "year": None,
                    }
                )
    validate(layers, grid)
    return layers, sources


def url_for(x, y, step):
    lat = f"{'N' if y >= 0 else 'S'}{abs(y):02d}"
    lon = f"{'E' if x >= 0 else 'W'}{abs(x):03d}"
    if step == 1:
        name = f"Copernicus_DSM_COG_10_{lat}_00_{lon}_00_DEM"
        return f"https://copernicus-dem-30m.s3.amazonaws.com/{name}/{name}.tif"
    return (
        "https://esa-worldcover.s3.eu-central-1.amazonaws.com/v200/2021/map/"
        f"ESA_WorldCover_10m_2021_v200_{lat}{lon}_Map.tif"
    )


def population(grid):
    # Request whole 30 arcsecond cells, without asking the service to invent detail.
    w, s, e, n = grid.bounds
    x, y = math.floor(w * 120), math.floor(s * 120)
    right, top = math.ceil(e * 120), math.ceil(n * 120)
    shape = (top - y, right - x)
    bounds = [k / 120 for k in (x, y, right, top)]
    params = {
        "bbox": ",".join(map(str, bounds)),
        "bboxSR": 4326,
        "imageSR": 4326,
        "size": f"{shape[1]},{shape[0]}",
        "format": "tiff",
        "pixelType": "F32",
        "noData": "-9999",
        "f": "image",
        "time": 1577836800000,
        "adjustAspectRatio": "false",
    }
    with requests.get(POP_URL, params=params, timeout=(10, 60)) as r:
        r.raise_for_status()
        if r.content[:2] not in (b"II", b"MM"):
            raise ValueError(f"WorldPop did not return a TIFF: {r.text[:150]}")
        with rasterio.MemoryFile(r.content) as mem, mem.open() as ds:
            if ds.shape != shape or not np.allclose(
                ds.bounds, bounds, rtol=0, atol=1e-7
            ):
                raise ValueError("Unexpected extent or dimensions from WorldPop")
            return align(ds, grid, 2), r.url


def read_cog(ds, grid, index):
    # Direct windowed reads allow GDAL to use the remote COG overviews.
    # Retain the source affine (including the half-cell offset of GLO-30).
    from rasterio.warp import reproject
    from rasterio.windows import Window

    if ds.crs != rasterio.crs.CRS.from_epsg(4326):
        raise ValueError("Unexpected remote coordinate system")
    win = ds.window(*grid.bounds)
    left = max(0, math.floor(win.col_off) - 2)
    top = max(0, math.floor(win.row_off) - 2)
    right = min(ds.width, math.ceil(win.col_off + win.width) + 2)
    bottom = min(ds.height, math.ceil(win.row_off + win.height) + 2)
    out = np.full((grid.size, grid.size), np.nan, dtype="float32")
    if right <= left or bottom <= top:
        return out
    win = Window(left, top, right - left, bottom - top)
    scale = max(1, max(win.width, win.height) / (grid.size * 2))
    h, w = math.ceil(win.height / scale), math.ceil(win.width / scale)
    part = ds.read(
        1,
        window=win,
        out_shape=(h, w),
        out_dtype="float32",
        resampling=RESAMPLING[index],
        masked=True,
    ).filled(np.nan)
    if index == 1:
        part[part == 0] = np.nan
    t = rasterio.transform.from_bounds(*ds.window_bounds(win), w, h)
    reproject(
        part,
        out,
        src_crs=ds.crs,
        src_transform=t,
        src_nodata=np.nan,
        dst_crs=ds.crs,
        dst_transform=grid.transform,
        dst_nodata=np.nan,
        resampling=RESAMPLING[index],
    )
    return out


def remote_block(url, grid, index):
    # A truncated HTTP 206 may only fail inside the TIFF decoder, after GDAL's
    # own HTTP retry logic. Reopen once with serial range requests.
    for attempt in range(2):
        try:
            with (
                rasterio.Env(
                    CPL_VSIL_CURL_NON_CACHED="/vsicurl/" + url,
                    GDAL_HTTP_MULTIRANGE="SERIAL" if attempt else "YES",
                    GDAL_HTTP_TIMEOUT="60" if attempt else "22",
                ),
                rasterio.open(url, driver="GTiff") as ds,
            ):
                return read_cog(ds, grid, index)
        except rasterio.errors.RasterioIOError as exc:
            if attempt:
                raise OSError(
                    f"Could not read {url}. No incomplete tile was cached."
                ) from exc
            print("Retrying interrupted TIFF read with serial requests", flush=True)


def download(grid):
    if len(list(grid.tiles(1))) > 16:
        raise ValueError(
            "Remote build limited to 16 one-degree tiles. Use local inputs for larger areas."
        )
    layers = np.full((3, grid.size, grid.size), np.nan, dtype="float32")
    sources = []
    with rasterio.Env(
        GDAL_DISABLE_READDIR_ON_OPEN="EMPTY_DIR",
        GDAL_HTTP_MULTIPLEX="NO",
        GDAL_HTTP_MAX_RETRY="1",
        GDAL_HTTP_RETRY_DELAY="1",
        CPL_VSIL_CURL_USE_HEAD="NO",
    ):
        for i, step in enumerate((1, 3)):
            urls = []
            for x, y in grid.tiles(step):
                url = url_for(x, y, step)
                print("Reading", url.rsplit("/", 1)[1], flush=True)
                part = remote_block(url, grid, i)
                np.copyto(layers[i], part, where=np.isfinite(part))
                urls.append(url)
            sources.append(
                {
                    "layer": LAYERS[i],
                    "urls": urls,
                    "dataset": (
                        "Copernicus DEM GLO-30 DSM",
                        "ESA WorldCover 2021 v200",
                    )[i],
                }
            )
    print("Reading WorldPop 2020", flush=True)
    layers[2], url = population(grid)
    sources.append(
        {
            "layer": LAYERS[2],
            "dataset": "WorldPop 2020, Esri, 30 arcsec",
            "urls": [url],
            "doi": "10.5258/SOTON/WP00674",
        }
    )
    validate(layers, grid)
    return layers, sources


def cached(grid, root, offline=False):
    key = hashlib.sha256(
        json.dumps([EDITION, grid.bounds, grid.size]).encode()
    ).hexdigest()
    index = root / "index.sqlite3"
    if index.is_file():
        with closing(
            sqlite3.connect(index.resolve().as_uri() + "?mode=ro", uri=True)
        ) as db:
            row = db.execute("SELECT digest FROM inputs WHERE id=?", (key,)).fetchone()
        if row:
            path = root / (key + ".tif")
            if path.is_file() and digest(path) == row[0]:
                print("Using verified cached reference", flush=True)
                return read_reference(path, grid)
    if offline:
        raise ValueError(
            "No verified cache entry for this bbox and resolution. Offline mode."
        )
    layers, sources = download(grid)
    root.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=root) as temp:
        temp_path = Path(temp) / "reference.tif"
        save_reference(temp_path, grid, layers, sources)
        sha = digest(temp_path)
        with closing(sqlite3.connect(index, timeout=30)) as db, db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS inputs (id TEXT PRIMARY KEY, digest TEXT NOT NULL)"
            )
            db.execute("INSERT OR REPLACE INTO inputs VALUES (?, ?)", (key, sha))
            temp_path.replace(root / (key + ".tif"))
    return layers, sources
