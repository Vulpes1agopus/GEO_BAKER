"""Clip and align local GeoTIFFs or public rasters. Cache only validated results."""

import hashlib
import json
import math
import os
import sqlite3
from contextlib import closing
from datetime import datetime, timezone
from inspect import signature
from pathlib import Path
from tempfile import TemporaryDirectory

import numpy as np
import rasterio
import requests
from rasterio.enums import Resampling
from rasterio.vrt import WarpedVRT

from .grid import LAYERS, validate
from .http_range import RangeSource

POP_URL = (
    "https://worldpop.arcgis.com/arcgis/rest/services/"
    "WorldPop_Population_Density_1km/ImageServer/exportImage"
)
GEDTM = (
    "https://s3.opengeohub.org/global/dtm/v1.2/"
    "gedtm_rf_m_30m_s_20060101_20151231_go_epsg.4326.3855_v1.2.tif"
)
DEM_SOURCES = ("glo30", "gedtm30")
POP_SERVICES = {"worldpop-1km": (120, "WP00674"), "worldpop-100m": (1200, "WP00645")}
LOCAL_POP = ("aspect", "ghs-pop-100m")
SUPPORTS_OPENER = "opener" in signature(rasterio.open).parameters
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
        crs=grid.crs,
        transform=grid.transform,
        width=grid.width,
        height=grid.height,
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


def reference_sources(ds, grid):
    if (
        ds.crs != rasterio.crs.CRS.from_string(grid.crs)
        or not ds.transform.almost_equals(grid.transform, precision=1e-10)
        or ds.shape != (grid.height, grid.width)
        or ds.descriptions != LAYERS
    ):
        raise ValueError("Unexpected GeoBaker reference grid")
    sources = json.loads(ds.tags().get("geobaker_sources", "[]"))
    if not isinstance(sources, list):
        raise ValueError("Invalid reference source list")  # noqa: TRY004
    return sources


def read_reference(path, grid):
    with rasterio.open(path, driver="GTiff") as ds:
        sources = reference_sources(ds, grid)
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
        crs=grid.crs,
        transform=grid.transform,
        width=grid.width,
        height=grid.height,
        dtype="float32",
        nodata=np.nan,
        resampling=RESAMPLING[index],
    ) as vrt:
        data = vrt.read(1, masked=True).filled(np.nan)
    if index == 1:
        data[data == 0] = np.nan
    return data


def local_population(grid, path, kind, sha=None):
    with rasterio.open(path, driver="GTiff") as ds:
        meta = {
            "layer": LAYERS[2],
            "file": path.name,
            "sha256": sha or digest(path),
            "crs": str(ds.crs),
            "pixel_size": ds.res,
            "year": None,
            "unit": "people/km²",
        }
        if kind == "ghs-pop-100m":
            if (
                ds.crs != rasterio.crs.CRS.from_string("ESRI:54009")
                or not np.allclose(ds.res, (100, 100), rtol=0, atol=0.001)
                or ds.transform.b
                or ds.transform.d
            ):
                raise ValueError(
                    "GHS-POP needs the original ESRI:54009 Mollweide 100 m count grid"
                )
            meta.update(
                dataset="GHS-POP 100 m", input_unit="people/cell", density_factor=100
            )
        elif kind == "aspect":
            meta.update(
                dataset="ASPECT total population",
                year=2020,
                input_unit="people/ha",
                density_factor=100,
                doi="10.6084/m9.figshare.27323106",
            )
        elif kind is not None:
            raise ValueError("Unknown local population source")
        # Both supported products have a constant conversion, so it commutes with averaging.
        density = align(ds, grid, 2)
        density *= meta.get("density_factor", 1)
        return density, meta


def local(grid, paths, population_source=None):
    layers = np.empty((3, grid.height, grid.width), dtype="float32")
    sources = []
    with rasterio.Env(GDAL_DISABLE_READDIR_ON_OPEN="TRUE", PROJ_NETWORK="OFF"):
        for i, path in enumerate(paths):
            if not path.is_file():
                raise ValueError(f"Missing local input: {path}")
            if i == 2:
                layers[i], meta = local_population(grid, path, population_source)
                sources.append(meta)
                continue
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


def url_for(x, y, step, cover_year=2021):
    lat = f"{'N' if y >= 0 else 'S'}{abs(y):02d}"
    lon = f"{'E' if x >= 0 else 'W'}{abs(x):03d}"
    if step == 1:
        name = f"Copernicus_DSM_COG_10_{lat}_00_{lon}_00_DEM"
        return f"https://copernicus-dem-30m.s3.amazonaws.com/{name}/{name}.tif"
    version = {2020: "v100", 2021: "v200"}[cover_year]
    return (
        f"https://esa-worldcover.s3.eu-central-1.amazonaws.com/{version}/{cover_year}/map/"
        f"ESA_WorldCover_10m_{cover_year}_{version}_{lat}{lon}_Map.tif"
    )


def _population_tile(url, bounds, shape, year):
    params = {
        "bbox": ",".join(map(str, bounds)),
        "bboxSR": 4326,
        "imageSR": 4326,
        "size": f"{shape[1]},{shape[0]}",
        "format": "tiff",
        "pixelType": "F32",
        "noData": "-9999",
        "f": "image",
        "time": int(datetime(year, 1, 1, tzinfo=timezone.utc).timestamp()) * 1000,
        "adjustAspectRatio": "false",
    }
    with requests.get(url, params=params, timeout=(10, 60)) as r:
        r.raise_for_status()
        if r.content[:2] not in (b"II", b"MM"):
            raise ValueError(f"WorldPop did not return a TIFF: {r.text[:150]}")
        with rasterio.MemoryFile(r.content) as mem, mem.open() as ds:
            if ds.shape != shape or not np.allclose(
                ds.bounds, bounds, rtol=0, atol=1e-7
            ):
                raise ValueError("Unexpected extent or dimensions from WorldPop")
            if (
                ds.count != 1
                or ds.crs != rasterio.crs.CRS.from_epsg(4326)
                or ds.transform.e >= 0
            ):
                raise ValueError("Unexpected WorldPop image grid")
            tile = ds.read(1, out_dtype="float32", masked=True).filled(np.nan)
            tile[tile == -9999] = np.nan
            if np.any(tile < 0) or np.isinf(tile).any():
                raise ValueError("Invalid WorldPop density")
            return tile, r.url


def population(grid, service, year):
    from rasterio.warp import reproject

    # Mosaic before averaging so a target pixel straddling requests sees both sides.
    rate, doi = POP_SERVICES[service]
    url = POP_URL.replace("1km", service.split("-")[1])
    w, s, e, n = grid.bounds
    x, y = math.floor(w * rate), math.floor(s * rate)
    right, top = math.ceil(e * rate), math.ceil(n * rate)
    data = np.empty((top - y, right - x), dtype="float32")
    urls = []
    for row in range(0, top - y, 2048):
        for col in range(0, right - x, 2048):
            chunk = data[row : row + 2048, col : col + 2048]
            h, width = chunk.shape
            bounds = [
                k / rate for k in (x + col, top - row - h, x + col + width, top - row)
            ]
            chunk[:], src = _population_tile(url, bounds, chunk.shape, year)
            urls.append(src)
    out = np.full((grid.height, grid.width), np.nan, dtype="float32")
    reproject(
        data,
        out,
        src_transform=rasterio.transform.from_origin(
            x / rate, top / rate, 1 / rate, 1 / rate
        ),
        dst_transform=grid.transform,
        src_crs="EPSG:4326",
        dst_crs=grid.crs,
        src_nodata=np.nan,
        dst_nodata=np.nan,
        resampling=RESAMPLING[2],
    )
    return out, {
        "layer": LAYERS[2],
        "dataset": f"WorldPop {year}, Esri, {3600 // rate} arcsec",
        "urls": urls,
        "year": year,
        "unit": "people/km²",
        "doi": "10.5258/SOTON/" + doi,
    }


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
    out = np.full((grid.height, grid.width), np.nan, dtype="float32")
    if right <= left or bottom <= top:
        return out
    win = Window(left, top, right - left, bottom - top)
    scale = max(1, max(win.width / grid.width, win.height / grid.height) / 2)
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
        dst_crs=grid.crs,
        dst_transform=grid.transform,
        dst_nodata=np.nan,
        resampling=RESAMPLING[index],
    )
    return out


def _read_segmented(url, grid, index):
    """Let GDAL seek over verified ranges without downloading the whole image."""
    with requests.Session() as session:
        source = RangeSource(session, url)

        try:
            with rasterio.Env(GDAL_DISABLE_READDIR_ON_OPEN="EMPTY_DIR"):
                if SUPPORTS_OPENER:
                    with rasterio.open(
                        "tile.tif", driver="GTiff", opener=source.open
                    ) as ds:
                        return read_cog(ds, grid, index)
                with (
                    source.open("tile.tif") as stream,
                    rasterio.io.FilePath(stream) as path,
                    path.open(driver="GTiff") as ds,
                ):
                    return read_cog(ds, grid, index)
        except (rasterio.errors.RasterioError, OSError):
            if source.error is not None:
                raise source.error from None
            raise


def remote_block(url, grid, index):
    try:
        with (
            rasterio.Env(
                CPL_VSIL_CURL_NON_CACHED="/vsicurl/" + url,
                GDAL_HTTP_TIMEOUT=os.environ.get("GDAL_HTTP_TIMEOUT", "22"),
                GDAL_HTTP_CONNECTTIMEOUT="12",
            ),
            rasterio.open(url, driver="GTiff") as ds,
        ):
            return read_cog(ds, grid, index)
    except rasterio.errors.RasterioIOError:
        print("Retrying interrupted TIFF read with smaller HTTP ranges", flush=True)
    try:
        return _read_segmented(url, grid, index)
    except (OSError, rasterio.errors.RasterioError) as exc:
        raise OSError(
            f"Could not read {url}. No incomplete tile was cached. {exc}"
        ) from exc


def download(
    grid, dem_source, cover_year, population_source, population_year, local_pop
):
    if len(list(grid.tiles(1))) > 16:
        raise ValueError(
            "Remote build limited to 16 one-degree tiles. Use local inputs for larger areas."
        )
    layers = np.full((3, grid.height, grid.width), np.nan, dtype="float32")
    sources = []
    with rasterio.Env(
        GDAL_DISABLE_READDIR_ON_OPEN="EMPTY_DIR",
        GDAL_HTTP_MULTIPLEX="NO",
        GDAL_HTTP_MAX_RETRY="1",
        GDAL_HTTP_RETRY_DELAY="1",
        CPL_VSIL_CURL_USE_HEAD="NO",
    ):
        for i, step in enumerate((1, 3)):
            if i == 0 and dem_source == "gedtm30":
                print("Reading GEDTM30 v1.2", flush=True)
                with rasterio.Env(CPL_VSIL_CURL_USE_HEAD="YES"):
                    layers[0] = remote_block(GEDTM, grid, 0)
                sources.append(
                    {
                        "layer": LAYERS[0],
                        "dataset": "GEDTM30 v1.2 DTM",
                        "urls": [GEDTM],
                        "license": "CC BY 4.0",
                        "doi": "10.5281/zenodo.15689805",
                    }
                )
                continue
            urls = []
            for x, y in grid.tiles(step):
                url = url_for(x, y, step, cover_year)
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
                        {
                            2020: "ESA WorldCover 2020 v100",
                            2021: "ESA WorldCover 2021 v200",
                        }[cover_year],
                    )[i],
                }
            )
    if local_pop is None:
        print("Reading", population_source, population_year, flush=True)
        layers[2], meta = population(grid, population_source, population_year)
    else:
        layers[2], meta = local_pop
    sources.append(meta)
    validate(layers, grid)
    return layers, sources


def cached(
    grid,
    root,
    offline=False,
    *,
    dem_source="glo30",
    cover_year=2021,
    population_source="worldpop-1km",
    population_year=2020,
    population_file=None,
):
    if dem_source not in DEM_SOURCES or cover_year not in (2020, 2021):
        raise ValueError("Unsupported terrain or land cover")
    fingerprint = None
    if population_file is not None:
        if population_source not in LOCAL_POP or not population_file.is_file():
            raise ValueError("Expected a local ASPECT or GHS-POP raster")
        fingerprint = {"file": population_file.name, "sha256": digest(population_file)}
    elif (
        population_source not in POP_SERVICES
        or type(population_year) is not int
        or not 2000 <= population_year <= 2020
    ):
        raise ValueError("Expected WorldPop and a year between 2000 and 2020")
    opts = [dem_source, cover_year, population_source, population_year]
    identity = (
        [EDITION, grid.bounds, grid.width]
        if grid.crs == "EPSG:4326"
        else [EDITION, "metric-v1", grid.crs, grid.extent, grid.width, grid.height]
    )
    if opts != ["glo30", 2021, "worldpop-1km", 2020]:
        identity.extend(["sources-v1", opts, fingerprint])
    key = hashlib.sha256(json.dumps(identity).encode()).hexdigest()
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
            "No verified cache entry for this bbox, resolution and data selection. Offline mode."
        )
    local_pop = None
    if fingerprint:
        with rasterio.Env(GDAL_DISABLE_READDIR_ON_OPEN="EMPTY_DIR", PROJ_NETWORK="OFF"):
            local_pop = local_population(
                grid, population_file, population_source, fingerprint["sha256"]
            )
        if not np.isfinite(local_pop[0]).any() or np.any(local_pop[0] < 0):
            raise ValueError("Invalid or missing local population coverage")
    layers, sources = download(grid, *opts, local_pop)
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
