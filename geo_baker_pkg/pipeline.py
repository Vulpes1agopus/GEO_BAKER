"""
Data Pipeline: Download + Bake

DEM: Element84 → Planetary Computer → Open-Elevation
Population: WorldPop ArcGIS ImageServer
Land cover: ESA WorldCover (Planetary Computer STAC)
Coastal fix: population as ground truth for water/land correction.
"""

import json
import math
import os
import time
import logging
import numpy as np
from pathlib import Path
from concurrent.futures import (
    ProcessPoolExecutor,
    ThreadPoolExecutor,
    as_completed,
    wait,
    FIRST_COMPLETED,
)

from .core import (
    DATA_DIR, TILE_DIR, STAC_PC, STAC_E84,
    OPEN_ELEVATION_URL, WORLDPOP_ARCGIS_URL,
    ZONE_WATER, ZONE_NATURAL, ESA_TO_ZONE, ESA_URBAN_CLASS, ESA_WATER_CLASS,
    _POP_NOISE_FLOOR, TARGET_SIZE, MAX_NODES, WATER_BYTE, DEFAULT_TERRAIN_CODEC,
    build_adaptive_tree, build_adaptive_pop_tree,
    navigate_qtr5, navigate_qtr6, navigate_qtr5_pop,
    decode_node_16, decode_node_qtr6, decode_pop_leaf_node,
    write_tile_binary, write_water_tile, wrap_terrain_tile, unwrap_terrain_tile,
    verify_tile, valid_tile_blob,
)

logger = logging.getLogger('geo_baker')

DEFAULT_TERRAIN_NODE_CAP = max(5000, min(MAX_NODES, int(os.environ.get("GEO_BAKER_TERRAIN_NODE_CAP", "24000"))))
DEFAULT_POP_NODE_CAP = max(2000, min(MAX_NODES, int(os.environ.get("GEO_BAKER_POP_NODE_CAP", "16000"))))


# ── Land Tile Index (ESA WorldCover via STAC) ───────────────────────

_land_tile_cache = None
_LAND_INDEX_CACHE_FILE = os.environ.get(
    "GEO_BAKER_LAND_INDEX_CACHE",
    str(DATA_DIR / "land_tiles.json"),
)

# If the STAC-derived land set is smaller than this, do not trust is_likely_ocean for bulk fixes
# (APIs may cap items; a sparse index makes whole latitude bands look like “ocean”).
MIN_LAND_INDEX_TILES_TRUST = 12_000


def _load_land_tile_cache():
    p = Path(_LAND_INDEX_CACHE_FILE)
    if not p.is_file():
        return None
    try:
        with p.open(encoding="utf-8") as f:
            payload = json.load(f)
        tiles = payload.get("tiles", []) if isinstance(payload, dict) else payload
        land = {(int(la), int(lo)) for la, lo in tiles}
        if land:
            logger.info("[LAND-INDEX] Loaded %s cells from %s", len(land), p)
            return land
    except Exception as e:
        logger.warning("[LAND-INDEX] Failed to read cache %s: %s", p, e)
    return None


def _save_land_tile_cache(land):
    if len(land) < MIN_LAND_INDEX_TILES_TRUST:
        return
    p = Path(_LAND_INDEX_CACHE_FILE)
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "source": "esa-worldcover-stac",
            "min_trust_count": MIN_LAND_INDEX_TILES_TRUST,
            "count": len(land),
            "tiles": sorted([list(x) for x in land]),
        }
        tmp = p.with_suffix(p.suffix + ".tmp")
        with tmp.open("w", encoding="utf-8") as f:
            json.dump(payload, f, separators=(",", ":"))
        tmp.replace(p)
        logger.info("[LAND-INDEX] Saved %s cells to %s", len(land), p)
    except Exception as e:
        logger.warning("[LAND-INDEX] Failed to write cache %s: %s", p, e)


def _esa_worldcover_land_tiles_in_bbox(cat, bbox_lonlat):
    """1° cells touched by esa-worldcover item bboxes inside (lon_min, lat_min, lon_max, lat_max)."""
    lon_min, lat_min, lon_max, lat_max = bbox_lonlat
    out = set()
    search = cat.search(
        collections=["esa-worldcover"],
        bbox=[lon_min, lat_min, lon_max, lat_max],
        max_items=2_000_000,
    )
    for item in search.items():
        b = item.bbox
        if not b or len(b) < 4:
            continue
        for la in range(int(np.floor(b[1])), int(np.ceil(b[3])) + 1):
            for lo in range(int(np.floor(b[0])), int(np.ceil(b[2])) + 1):
                if -90 <= la < 90 and -180 <= lo < 180:
                    out.add((la, lo))
    return out


def _build_land_tile_set():
    global _land_tile_cache
    if _land_tile_cache is not None:
        return _land_tile_cache
    cached = _load_land_tile_cache()
    if cached is not None:
        _land_tile_cache = cached
        return _land_tile_cache
    land = set()
    try:
        import pystac_client
        try:
            import planetary_computer
            cat = pystac_client.Client.open(STAC_PC, modifier=planetary_computer.sign_inplace)
        except Exception:
            cat = pystac_client.Client.open(STAC_PC)
        for bbox in (
            (-180, -90, 0, 0),
            (0, -90, 180, 0),
            (-180, 0, 0, 90),
            (0, 0, 180, 90),
        ):
            land |= _esa_worldcover_land_tiles_in_bbox(cat, bbox)
        if len(land) < MIN_LAND_INDEX_TILES_TRUST:
            logger.warning(
                "[LAND-INDEX] Sparse after quadrants (%s); merging full-bbox pass",
                len(land),
            )
            land |= _esa_worldcover_land_tiles_in_bbox(cat, (-180, -90, 180, 90))
    except Exception as e:
        logger.warning("[LAND-INDEX] ESA STAC land index failed: %s", e)
        land = set()
    _save_land_tile_cache(land)
    _land_tile_cache = land
    return land


def land_index_sufficient():
    """True if ESA land tile count is large enough for ocean/land heuristics."""
    return len(_build_land_tile_set()) >= MIN_LAND_INDEX_TILES_TRUST


def is_likely_ocean(lat, lon):
    land = _build_land_tile_set()
    if len(land) < MIN_LAND_INDEX_TILES_TRUST:
        return False
    return (int(np.floor(lat)), int(np.floor(lon))) not in land


# ── STAC Utilities ─────────────────────────────────────────────────

_stac_catalog_cache = {}


def _open_stac(url):
    if url in _stac_catalog_cache:
        return _stac_catalog_cache[url]
    import pystac_client
    if url == STAC_PC:
        try:
            import planetary_computer
            cat = pystac_client.Client.open(url, modifier=planetary_computer.sign_inplace)
            _stac_catalog_cache[url] = cat
            return cat
        except Exception:
            pass
    cat = pystac_client.Client.open(url)
    _stac_catalog_cache[url] = cat
    return cat


def _fetch_raster(url, bbox, band=1):
    import rasterio
    for attempt in range(2):
        try:
            ds = rasterio.open(url)
            try:
                window = rasterio.windows.from_bounds(*bbox, ds.transform)
                data = ds.read(band, window=window, fill_value=0, boundless=True)
            finally:
                ds.close()
            if data is not None:
                return data
        except Exception:
            if attempt == 1: return None
            time.sleep(1)
    return None


def _raster_nonzero_fraction(data):
    if data is None:
        return 0.0
    a = np.asarray(data)
    if a.size == 0:
        return 0.0
    finite = np.isfinite(a)
    if not np.any(finite):
        return 0.0
    return float(np.count_nonzero(np.abs(a[finite]) > 1e-6) / max(int(np.count_nonzero(finite)), 1))


def _inset_bbox(bbox, eps=0.001):
    left, bottom, right, top = bbox
    if right - left <= eps * 2 or top - bottom <= eps * 2:
        return bbox
    return [left + eps, bottom + eps, right - eps, top - eps]


def _merge_nonzero_raster(base, data):
    """Fill zero/no-data holes in one STAC read with non-zero pixels from another."""
    if data is None:
        return base
    arr = np.asarray(data)
    if arr.size == 0:
        return base
    if base is None:
        return arr.copy()
    if base.shape != arr.shape:
        return base
    out = base.copy()
    fill = np.isfinite(arr) & (np.abs(arr) > 1e-6)
    holes = (~np.isfinite(out)) | (np.abs(out) <= 1e-6)
    out[holes & fill] = arr[holes & fill]
    return out


def _fetch_stac_raster(stac_url, collection, bbox, asset_keys=("data", "DEM"),
                       min_nonzero_fraction=0.0, search_bbox=None):
    """Unified STAC raster fetcher for DEM and ESA.

    DEM COG footprints often do not align to GeoBaker's 1 degree cells. A
    single item can return a mostly valid window with zero-filled strips where
    it does not cover the requested bbox.  For DEM reads, callers pass a
    positive min_nonzero_fraction; in that mode we merge candidate assets by
    filling zero/no-data holes with non-zero pixels from later candidates.
    """
    try:
        cat = _open_stac(stac_url)
        items = list(cat.search(collections=[collection], bbox=search_bbox or bbox, max_items=20).items())
        if not items: return None
        try:
            import shapely.geometry as sg
            target = sg.box(*bbox)
            items = sorted(items, key=lambda it: target.intersection(
                sg.box(*it.bbox)).area if it.bbox and len(it.bbox) >= 4 else 0, reverse=True)
        except ImportError:
            pass
        best_data = None
        best_fraction = -1.0
        merged = None
        merged_fraction = -1.0
        for item in items:
            for key in asset_keys:
                asset = item.assets.get(key)
                if asset and asset.href:
                    data = _fetch_raster(asset.href, bbox)
                    if data is None:
                        continue
                    if min_nonzero_fraction <= 0:
                        return data
                    frac = _raster_nonzero_fraction(data)
                    if frac > best_fraction:
                        best_fraction = frac
                        best_data = data
                    merged = _merge_nonzero_raster(merged, data)
                    merged_fraction = _raster_nonzero_fraction(merged)
                    if merged_fraction >= min_nonzero_fraction and merged_fraction >= 0.995:
                        return merged
        if min_nonzero_fraction <= 0:
            return best_data
        if merged is not None and merged_fraction > best_fraction:
            return merged
        return best_data
    except Exception:
        pass
    return None


# ── DEM Source Ranking ─────────────────────────────────────────────

_DEM_SPEED_FILE = os.environ.get("GEO_BAKER_DEM_SPEED_FILE", "data/dem_speed.json")
_DEM_SOURCES = [(STAC_E84, "cop-dem-glo-30"), (STAC_PC, "cop-dem-glo-30")]


def _rank_dem_sources_main():
    results = []
    bbox = [10, 48, 11, 49]
    for url, col in _DEM_SOURCES:
        t0 = time.time()
        try:
            data = _fetch_stac_raster(url, col, bbox)
            if data is not None:
                mbps = data.nbytes / (1024 * 1024) / max(time.time() - t0, 0.01)
                results.append({"url": url, "collection": col, "mbps": mbps})
                logger.info(f"[SPEED] {url.split('//')[1].split('/')[0]}: {mbps:.1f} MB/s")
                continue
        except Exception:
            pass
        results.append({"url": url, "collection": col, "mbps": 0.0})
    results.sort(key=lambda x: x["mbps"], reverse=True)
    try:
        import json
        Path(_DEM_SPEED_FILE).parent.mkdir(parents=True, exist_ok=True)
        with open(_DEM_SPEED_FILE, 'w') as f:
            json.dump(results, f)
    except Exception:
        pass


def _ranked_dem_sources():
    try:
        import json
        with open(_DEM_SPEED_FILE) as f:
            ranked = [(r["url"], r["collection"]) for r in json.load(f) if r["mbps"] > 0]
            # A slow or failed speed test must not disable a DEM source forever.
            return ranked + [source for source in _DEM_SOURCES if source not in ranked]
    except Exception:
        return _DEM_SOURCES


# ── Downloads ──────────────────────────────────────────────────────

def _is_empty(data):
    if data is None: return True
    a = np.asarray(data)
    return not np.any(np.isfinite(a) & (a != 0))


_terrarium_session = None
_terrarium_tile_cache = {}


def _get_terrarium_session():
    global _terrarium_session
    if _terrarium_session is None:
        import requests
        _terrarium_session = requests.Session()
        _terrarium_session.headers.update({
            'User-Agent': 'GeoBaker/1.0',
            'Connection': 'keep-alive',
        })
    return _terrarium_session


def _terrarium_tile_xy(lon, lat, zoom):
    lat = max(min(float(lat), 85.05112878), -85.05112878)
    n = 2 ** zoom
    x = int((float(lon) + 180.0) / 360.0 * n)
    lat_rad = math.radians(lat)
    y = int((1.0 - math.asinh(math.tan(lat_rad)) / math.pi) / 2.0 * n)
    return max(0, min(n - 1, x)), max(0, min(n - 1, y))


def _terrarium_pixel_xy(lon, lat, zoom):
    lat = max(min(float(lat), 85.05112878), -85.05112878)
    n = 2 ** zoom
    x = (float(lon) + 180.0) / 360.0 * n * 256.0
    lat_rad = math.radians(lat)
    y = (1.0 - math.asinh(math.tan(lat_rad)) / math.pi) / 2.0 * n * 256.0
    return x, y


def _fetch_terrarium_tile(zoom, x, y):
    key = (zoom, x, y)
    cached = _terrarium_tile_cache.get(key)
    if cached is not None:
        return cached
    try:
        from PIL import Image
        from io import BytesIO
        url = f"https://s3.amazonaws.com/elevation-tiles-prod/terrarium/{zoom}/{x}/{y}.png"
        resp = _get_terrarium_session().get(url, timeout=30)
        if resp.status_code != 200 or len(resp.content) < 100:
            return None
        arr = np.asarray(Image.open(BytesIO(resp.content)).convert('RGB'), dtype=np.float32)
        elev = arr[:, :, 0] * 256.0 + arr[:, :, 1] + arr[:, :, 2] / 256.0 - 32768.0
        if len(_terrarium_tile_cache) > 256:
            _terrarium_tile_cache.clear()
        _terrarium_tile_cache[key] = elev
        return elev
    except Exception:
        return None


def _download_terrarium_dem(lat, lon, zoom=10, target_size=512):
    """North-up Terrarium raster. Fetch each XYZ tile at most once per request."""
    # Mercator cannot represent the polar caps. Do not duplicate the last
    # valid row or request out-of-range XYZ tiles there.
    if lat < -85 or lat + 1 > 85:
        return None
    centers = (np.arange(target_size, dtype=np.float64) + 0.5) / target_size
    lats = lat + 1 - centers
    lons = lon + centers
    scale = (2 ** zoom) * 256
    px = (lons + 180) / 360 * scale
    py = (1 - np.arcsinh(np.tan(np.radians(lats))) / np.pi) / 2 * scale
    tx, ix = np.divmod(px.astype(int), 256)
    ty, iy = np.divmod(py.astype(int), 256)
    out = np.zeros((target_size, target_size), dtype=np.float32)
    found = False
    for x in np.unique(tx):
        cols = np.flatnonzero(tx == x)
        for y in np.unique(ty):
            tile = _fetch_terrarium_tile(zoom, int(x), int(y))
            if tile is None:
                continue
            rows = np.flatnonzero(ty == y)
            out[np.ix_(rows, cols)] = tile[np.ix_(iy[rows], ix[cols])]
            found = True
    return out if found else None


def _download_dem(lat, lon, max_conn=200):
    bbox = [lon, lat, lon + 1, lat + 1]
    search_bbox = _inset_bbox(bbox)
    for url, col in _ranked_dem_sources():
        try:
            dem = _fetch_stac_raster(url, col, bbox, min_nonzero_fraction=0.01,
                                     search_bbox=search_bbox)
            if not _is_empty(dem): return dem
        except Exception:
            continue
    try:
        dem = _download_terrarium_dem(lat, lon)
        if not _is_empty(dem):
            return dem
    except Exception:
        pass
    try:
        dem = _download_open_elevation(lat, lon, max_conn)
        if not _is_empty(dem):
            return dem
    except Exception:
        pass
    return None


_pop_session = None


def _get_pop_session():
    global _pop_session
    if _pop_session is None:
        import requests
        _pop_session = requests.Session()
        _pop_session.headers.update({'Connection': 'keep-alive'})
    return _pop_session


def _download_pop(lat, lon):
    params = {
        "bbox": f"{lon},{lat},{lon+1},{lat+1}",
        "bboxSR": "4326", "imageSR": "4326",
        "size": f"{TARGET_SIZE},{TARGET_SIZE}",
        "format": "tiff", "pixelType": "F32", "noData": "-9999", "f": "image",
    }
    try:
        resp = _get_pop_session().get(WORLDPOP_ARCGIS_URL, params=params, timeout=60)
        if resp.status_code == 200 and len(resp.content) > 1000:
            import rasterio
            from io import BytesIO
            with rasterio.open(BytesIO(resp.content)) as ds:
                data = ds.read(1)
                return np.where(np.isfinite(data) & (data > 0), data, 0)
    except Exception:
        pass
    return None


def _download_esa(lat, lon):
    bbox = [lon, lat, lon + 1, lat + 1]
    try:
        data = _fetch_stac_raster(STAC_PC, "esa-worldcover", bbox,
                                  asset_keys=("data", "map"),
                                  search_bbox=_inset_bbox(bbox))
        return None if data is None else data.astype(np.uint8)
    except Exception:
        return None


def _concurrent_download(lat, lon, max_conn=200):
    import threading
    results = {}

    def _dl(key, fn, *a):
        try: results[key] = fn(*a)
        except Exception: pass

    threads = [
        threading.Thread(target=_dl, args=('dem', _download_dem, lat, lon, max_conn)),
        threading.Thread(target=_dl, args=('pop', _download_pop, lat, lon)),
        threading.Thread(target=_dl, args=('esa', _download_esa, lat, lon)),
    ]
    deadline = time.monotonic() + 120
    for t in threads:
        t.daemon = True
        t.start()
    for t in threads:
        t.join(timeout=max(0, deadline - time.monotonic()))
    return results.get('dem'), results.get('pop'), results.get('esa')


# ── Data Processing ────────────────────────────────────────────────

def _build_zone_layers(esa_data):
    if esa_data is not None:
        # ESA class 80 is explicit water. Class 0 is no-coverage/ocean in
        # WorldCover COGs; keep it protected from DEM/pop rescue to avoid
        # creating fake land between open ocean and real coastlines.
        zone = np.full_like(esa_data, ZONE_WATER, dtype=np.uint8)
        for cls, zv in ESA_TO_ZONE.items():
            zone[esa_data == cls] = zv
        urban = (esa_data == ESA_URBAN_CLASS).astype(np.uint8)
        explicit_water = (esa_data == ESA_WATER_CLASS)
        no_coverage = (esa_data == 0)
        protected_water = explicit_water | no_coverage
        explicit_land = (~protected_water) & (zone != ZONE_WATER)
        return (zone, urban, protected_water.astype(np.uint8),
                explicit_land.astype(np.uint8), no_coverage.astype(np.uint8))
    return (np.full((TARGET_SIZE, TARGET_SIZE), ZONE_NATURAL, dtype=np.uint8),
            np.zeros((TARGET_SIZE, TARGET_SIZE), dtype=np.uint8),
            np.zeros((TARGET_SIZE, TARGET_SIZE), dtype=np.uint8),
            np.ones((TARGET_SIZE, TARGET_SIZE), dtype=np.uint8),
            np.zeros((TARGET_SIZE, TARGET_SIZE), dtype=np.uint8))


def _build_zone_grid(esa_data):
    zone, urban, *_ = _build_zone_layers(esa_data)
    return zone, urban


def align_tile_data(dem, pop, zone, urban=None, explicit_water=None, explicit_land=None, no_coverage=None, target_size=TARGET_SIZE):
    import scipy.ndimage

    def _resize(arr, sz):
        if arr is None: return np.zeros((sz, sz), dtype=np.float32)
        if arr.shape == (sz, sz): return arr
        zy, zx = sz / arr.shape[0], sz / arr.shape[1]
        order = 0 if arr.dtype in (np.uint8, np.int16, np.int32) else 1
        return scipy.ndimage.zoom(arr, (zy, zx), order=order).astype(arr.dtype)

    return (_resize(dem, target_size), _resize(pop, target_size),
            _resize(zone, target_size),
            _resize(urban, target_size) if urban is not None else None,
            _resize(explicit_water, target_size).astype(bool) if explicit_water is not None else None,
            _resize(explicit_land, target_size).astype(bool) if explicit_land is not None else None,
            _resize(no_coverage, target_size).astype(bool) if no_coverage is not None else None)


def patch_dem_zero_holes(lat, lon, dem, zero_fraction_threshold=0.001):
    """Patch zero-valued DEM holes with Terrarium before water/land cleanup."""
    if dem is None:
        return dem
    a = np.asarray(dem)
    if a.size == 0:
        return dem
    finite = np.isfinite(a)
    if not np.any(finite):
        return dem
    holes = finite & (np.abs(a) <= 1e-6)
    hole_fraction = float(np.count_nonzero(holes) / max(a.size, 1))
    if hole_fraction < zero_fraction_threshold:
        return dem
    try:
        terr = _download_terrarium_dem(lat, lon, target_size=512)
        if terr is None or terr.size == 0:
            return dem
        if terr.shape != a.shape:
            import scipy.ndimage
            zy, zx = a.shape[0] / terr.shape[0], a.shape[1] / terr.shape[1]
            terr = scipy.ndimage.zoom(terr, (zy, zx), order=1).astype(a.dtype)
        patch = holes & np.isfinite(terr) & (np.abs(terr) > 1e-6)
        if np.any(patch):
            out = a.copy()
            out[patch] = terr[patch]
            logger.debug(
                "[FIX] dem-hole patch %s_%s: holes=%.1f%% patched=%.1f%%",
                lon, lat, hole_fraction * 100.0,
                np.count_nonzero(patch) / max(a.size, 1) * 100.0,
            )
            return out
    except Exception:
        return dem
    return dem


def fix_water_consistency(dem, pop, zone, urban, explicit_water=None, coastal_threshold=10.0):
    """Apply final water invariants without inventing land from ocean/no-coverage.

    ``explicit_water`` is a protected-water mask.  It includes ESA class 80 and
    ESA class 0/no-coverage.  Population and positive DEM are intentionally not
    allowed to rescue those pixels into land; that was the source of fake
    natural strips between ocean and coastlines.
    """
    if zone is None or pop is None:
        return
    protected = np.asarray(explicit_water, dtype=bool) if explicit_water is not None else np.zeros_like(zone, dtype=bool)
    inferred_water = (zone == ZONE_WATER) & ~protected

    # Pass 1: keep only genuinely inferred water rescue. ESA water and class-0
    # ocean/no-coverage are protected, so population cannot create offshore land.
    coast = inferred_water & (pop > coastal_threshold)
    if np.any(coast):
        zone[coast] = ZONE_NATURAL
        if urban is not None:
            urban[coast] = 0
        logger.debug(f"[FIX] coastal inferred-water->land: {int(np.sum(coast))} px")

    # Pass 2: positive DEM can rescue only non-protected inferred water.
    if dem is not None:
        inferred_water = (zone == ZONE_WATER) & ~protected
        land = inferred_water & (dem > 0)
        if np.any(land):
            zone[land] = ZONE_NATURAL
            logger.debug(f"[FIX] elev>0 inferred-water: {int(np.sum(land))} px")

    # Pass 3: bathymetry fallback may confirm inferred water, but
    # it must never overwrite explicit ESA land.  Negative-elevation land exists
    # around the Caspian, Dead Sea, Qattara Depression, salt lakes, and sparse
    # coasts, so dem<0 alone is not evidence that a land zone is water.
    if dem is not None:
        inferred_water = (zone == ZONE_WATER) & ~protected
        bathy = inferred_water & (dem < -5.0) & (pop <= _POP_NOISE_FLOOR)
        if np.any(bathy):
            zone[bathy] = ZONE_WATER
            if urban is not None:
                urban[bathy] = 0
            logger.debug(f"[FIX] bathy inferred-water<0: {int(np.sum(bathy))} px")

    # Pass 4: water zones must have zero pop/urban/elevation in the packed game layer.
    water = zone == ZONE_WATER
    if dem is not None:
        dem[water] = 0
    pop[water] = 0
    if urban is not None:
        urban[water] = 0


# ── Runtime Tuning ─────────────────────────────────────────────────

def configure_runtime_tuning(max_conn=120, workers=16, **_):
    for k, v in {
        'GDAL_HTTP_TIMEOUT': '120', 'GDAL_HTTP_CONNECTTIMEOUT': '30',
        'GDAL_HTTP_MAX_RETRY': '5', 'GDAL_HTTP_RETRY_DELAY': '2',
        'GDAL_HTTP_KEEPALIVE': 'YES', 'GDAL_HTTP_MULTIPLEX': 'YES',
        'GDAL_HTTP_MERGE_CONSECUTIVE_RANGES': 'YES',
        'AWS_NO_SIGN_REQUEST': 'YES', 'AWS_EC2_METADATA_DISABLED': 'TRUE',
        'GDAL_DISABLE_READDIR_ON_OPEN': 'EMPTY_DIR',
    }.items():
        os.environ.setdefault(k, v)
    os.environ['AWS_NO_SIGN_REQUEST'] = 'YES'


# ── Bake Core ──────────────────────────────────────────────────────

def _tile_paths(lat, lon):
    return (os.path.join(TILE_DIR, f"{lon}_{lat}.qtree"),
            os.path.join(TILE_DIR, f"{lon}_{lat}.pop"))


def _write_water(lat, lon):
    Path(TILE_DIR).mkdir(parents=True, exist_ok=True)
    for p in _tile_paths(lat, lon):
        write_water_tile(p)


def _tile_node_budgets(zone, pop):
    terrain_cap = DEFAULT_TERRAIN_NODE_CAP
    pop_cap = DEFAULT_POP_NODE_CAP
    if zone is None:
        return terrain_cap, pop_cap

    z = np.asarray(zone)
    counts = np.bincount(z.ravel().astype(int), minlength=4)
    zone_mixed = np.count_nonzero(counts) > 1
    water_mixed = counts[ZONE_WATER] > 0 and counts[ZONE_WATER] < z.size
    max_pop = float(np.nanmax(pop)) if pop is not None and pop.size else 0.0

    if water_mixed and max_pop > 50:
        terrain_budget = min(terrain_cap, 24000)
    elif water_mixed:
        terrain_budget = min(terrain_cap, 20000)
    elif zone_mixed or max_pop > 50:
        terrain_budget = min(terrain_cap, 14000)
    else:
        terrain_budget = min(terrain_cap, 10000)

    if max_pop > 5000:
        pop_budget = pop_cap
    elif max_pop > 1000:
        pop_budget = min(pop_cap, 12000)
    elif max_pop > 10:
        pop_budget = min(pop_cap, 6000)
    else:
        pop_budget = min(pop_cap, 2000)
    return terrain_budget, pop_budget


def _compute_tile(lat, lon, dem, pop, zone, urban):
    Path(TILE_DIR).mkdir(parents=True, exist_ok=True)
    has_pop = pop is not None and np.any(pop > 10.0)
    if np.all(zone == ZONE_WATER) and not has_pop:
        _write_water(lat, lon)
        return {'status': 'water', 'nodes': 0}

    qtree_path, pop_path = _tile_paths(lat, lon)
    terrain_budget, pop_budget = _tile_node_budgets(zone, pop)

    split_stats = {}
    terrain = build_adaptive_tree(
        dem, zone, pop, max_nodes=terrain_budget, codec=DEFAULT_TERRAIN_CODEC, stats=split_stats
    )
    terrain_decode = decode_node_qtr6 if DEFAULT_TERRAIN_CODEC == 'qtr6' else decode_node_16
    if not verify_tile(terrain, terrain_decode):
        raise ValueError(f"[VERIFY] {lon}_{lat}: invalid terrain tree")
    nc = len(terrain) // 2
    if nc >= terrain_budget - 64:
        logger.warning(f"[BUDGET] {lon}_{lat}: terrain nodes near budget ({nc}/{terrain_budget})")

    pnc = 0
    if pop is not None:
        pop_tree = build_adaptive_pop_tree(pop, urban, max_nodes=pop_budget)
        if not verify_tile(pop_tree, decode_pop_leaf_node):
            raise ValueError(f"[VERIFY] {lon}_{lat}: invalid population tree")
        pnc = len(pop_tree) // 2
        if pnc >= pop_budget - 64:
            logger.warning(f"[BUDGET] {lon}_{lat}: pop nodes near budget ({pnc}/{pop_budget})")

    # Finish and validate both layers before publishing either one.
    if pop is not None:
        write_tile_binary(pop_tree, pop_path)
    write_tile_binary(wrap_terrain_tile(terrain, DEFAULT_TERRAIN_CODEC), qtree_path)

    split_detail = (
        f"split=elev:{split_stats.get('split_elevation', 0)} "
        f"zone_water:{split_stats.get('split_zone_water', 0)} "
        f"zone_land:{split_stats.get('split_zone_land', 0)} "
        f"forced:{split_stats.get('forced', 0)} "
        f"budget_stop:{split_stats.get('budget_stop', 0)} "
        f"depth_stop:{split_stats.get('depth_stop', 0)}"
    )
    return {
        'status': 'ok',
        'nodes': nc,
        'detail': f"nodes={nc}/{terrain_budget}, pop_nodes={pnc}/{pop_budget}, {split_detail}",
    }


def _bake_tile_core(lat, lon, offline=False, max_conn=200,
                    skip_ocean=True, no_data_water=False):
    t0 = time.time()

    if not (-90 <= lat < 90 and -180 <= lon < 180):
        raise ValueError(f"Tile outside global grid: {lon},{lat}")
    if offline:
        return _cached_tile(lat, lon)

    terrain_path = Path(_tile_paths(lat, lon)[0])
    existing_land = terrain_path.is_file() and terrain_path.stat().st_size > 1

    def ocean_result():
        # All-zero coverage or a transient download error must not erase a
        # previous data tile. --no-data-water is an explicit override.
        if existing_land and not no_data_water:
            return {'status': 'no_data', 'nodes': 0, 'detail': 'preserved existing terrain'}
        _write_water(lat, lon)
        return {'status': 'ocean', 'nodes': 0}

    if skip_ocean and is_likely_ocean(lat, lon):
        esa = _download_esa(lat, lon)
        if esa is not None:
            zg, _ = _build_zone_grid(esa)
            if zg.size and np.all(zg == ZONE_WATER):
                return ocean_result()
            if abs(lat) >= 80:
                return {'status': 'no_data', 'nodes': 0}
        else:
            # Land index is coarse and may miss islands/coastal land.  If ESA misses,
            # continue into DEM/Terrarium fallback instead of writing a whole water tile.
            pass

    dem, pop, esa = _concurrent_download(lat, lon, max_conn)
    dl_t = time.time() - t0

    if dem is None or not dem.size or not np.all(np.isfinite(dem)):
        if no_data_water:
            _write_water(lat, lon)
            return {'status': 'ocean', 'nodes': 0}
        if esa is None: esa = _download_esa(lat, lon)
        if esa is not None:
            zg, _ = _build_zone_grid(esa)
            if zg.size and np.all(zg == ZONE_WATER):
                return ocean_result()
        return {'status': 'no_data', 'nodes': 0}

    # A missing population download is not evidence of an uninhabited tile.
    # Never replace a known tile with invented all-natural coverage.
    if esa is None and (existing_land or not np.any(dem > 0)):
        return {'status': 'no_data', 'nodes': 0, 'detail': 'missing land cover'}
    if esa is not None and esa.size and np.all((esa == ESA_WATER_CLASS) | (esa == 0)):
        return ocean_result()
    if pop is None:
        return {'status': 'no_data', 'nodes': 0, 'detail': 'missing population'}
    zone, urban, explicit_water, explicit_land, no_coverage = _build_zone_layers(esa)
    aligned = align_tile_data(dem, pop, zone, urban, explicit_water, explicit_land, no_coverage)
    if len(aligned) == 4:
        # Compatibility for tests or external callers monkeypatching the old
        # four-value align_tile_data signature.
        dem, pop, zone, urban = aligned
        explicit_water = None
    elif len(aligned) == 5:
        dem, pop, zone, urban, explicit_water = aligned
    else:
        dem, pop, zone, urban, explicit_water, explicit_land, no_coverage = aligned
    dem = patch_dem_zero_holes(lat, lon, dem)
    fix_water_consistency(dem, pop, zone, urban, explicit_water)
    if np.all(zone == ZONE_WATER):
        result = ocean_result()
        result['timings'] = {'download': dl_t, 'quadtree': 0.0, 'total': time.time() - t0}
        return result

    qt0 = time.time()
    result = _compute_tile(lat, lon, dem, pop, zone, urban)
    result['timings'] = {'download': dl_t, 'quadtree': time.time() - qt0,
                         'total': time.time() - t0}
    return result


def _bake_tile_worker(lat, lon, offline=False, max_conn=200,
                      skip_ocean=True, no_data_water=False):
    try:
        result = _bake_tile_core(lat, lon, offline=offline, max_conn=max_conn,
                                 skip_ocean=skip_ocean, no_data_water=no_data_water)
        s = result['status'].upper()
        t = result.get('timings', {})
        if s == 'OK':
            logger.info(f"[OK] {lon}_{lat}: {result.get('detail','')} | "
                        f"total={t.get('total',0):.1f}s dl={t.get('download',0):.1f}s")
        elif s not in ('OCEAN', 'WATER'):
            logger.warning(f"[{s}] {lon}_{lat}")
        return result
    except Exception as e:
        logger.error(f"[ERROR] {lon}_{lat}: {e}")
        return {'status': 'error', 'nodes': 0, 'detail': str(e)}


def bake_tile(lat, lon, offline=False, max_conn=200, skip_ocean=True,
              no_data_water=False):
    if offline:
        return _bake_tile_core(lat, lon, offline=True)
    try:
        result = _bake_tile_core(lat, lon, max_conn=max_conn, skip_ocean=skip_ocean,
                                 no_data_water=no_data_water)
    except Exception:
        if -90 <= lat < 90 and -180 <= lon < 180:
            _update_retry(lat, lon, {'status': 'error'})
        raise
    _update_retry(lat, lon, result)
    return result


# ── Batch Processing ──────────────────────────────────────────────────

# If no tile completes within this many seconds, assume workers are hung (network / IO) and stop the batch.
DEFAULT_BATCH_IDLE_TIMEOUT_S = 900


def _run_tile_batch(tile_list, workers, max_conn, start_time,
                    phase_label, no_data_water=False, idle_timeout_s=None,
                    skip_ocean=True):
    import sys as _sys
    if idle_timeout_s is None:
        idle_timeout_s = DEFAULT_BATCH_IDLE_TIMEOUT_S
    idle_timeout_s = int(idle_timeout_s)

    total = len(tile_list)
    done = 0
    stats = {'ok': 0, 'water': 0, 'ocean': 0, 'no_data': 0, 'no_land': 0, 'error': 0}
    node_sum = dl_sum = qt_sum = 0.0

    def _progress_line(force_log=False):
        elapsed = time.time() - start_time
        rate = done / max(elapsed, 0.1)
        eta_sec = (total - done) / max(rate, 0.01)
        pct = done / max(total, 1) * 100

        bar_len = 30
        filled = int(bar_len * done / max(total, 1))
        bar = '#' * filled + '-' * (bar_len - filled)

        avg_nodes = node_sum / max(stats['ok'], 1)
        avg_dl = dl_sum / max(done, 1)
        avg_qt = qt_sum / max(stats['ok'], 1)
        eta_min = int(eta_sec // 60)
        eta_rem = int(eta_sec % 60)

        msg = (
            f"[{phase_label}] [{bar}] {pct:.1f}% ({done}/{total}) "
            f"land={stats['ok']} water={stats['water']} ocean={stats['ocean']} err={stats['error']} "
            f"avg_nodes={avg_nodes:.0f} avg_dl={avg_dl:.1f}s avg_qt={avg_qt:.1f}s "
            f"{rate:.2f}T/s ETA:{eta_min}m{eta_rem:02d}s"
        )
        _sys.stdout.write(f"\r  {msg}   ")
        _sys.stdout.flush()
        if force_log or done % 10 == 0 or done == total:
            logger.info(msg)

    def _consume_future(fut, la, lo):
        nonlocal done, node_sum, dl_sum, qt_sum
        try:
            r = fut.result()
        except Exception as e:
            logger.error(f"[{phase_label}] future error {lo}_{la}: {e}")
            r = {'status': 'error', 'detail': str(e)}
        _update_retry(la, lo, r)
        s = r.get('status', 'error')
        stats[s] = stats.get(s, 0) + 1
        t = r.get('timings', {})
        dl_sum += t.get('download', 0)
        qt_sum += t.get('quadtree', 0)
        if s == 'ok':
            node_sum += r.get('nodes', 0)
        done += 1
        if done % 5 == 0 or done == total:
            _progress_line()

    if not total:
        return stats
    pool = ProcessPoolExecutor(max_workers=workers)
    # Avoid allocating 64,800 futures and queuing an entire globe up front.
    remaining = iter(tile_list)
    pending = {}
    try:
        while True:
            while len(pending) < 2 * workers:
                tile = next(remaining, None)
                if tile is None:
                    break
                la, lo = tile
                fut = pool.submit(_bake_tile_worker, la, lo, False, max_conn, skip_ocean, no_data_water)
                pending[fut] = tile
            if not pending:
                break
            completed, _ = wait(pending, timeout=idle_timeout_s if idle_timeout_s > 0 else None,
                                return_when=FIRST_COMPLETED)
            if not completed:
                logger.error("[%s] Idle for %ss. %d unfinished tiles. Re-run the same area to resume.",
                             phase_label, idle_timeout_s, total - done)
                for f in pending:
                    f.cancel()
                if hasattr(pool, "terminate_workers"):
                    pool.terminate_workers()
                stats['error'] += total - done
                break
            for fut in completed:
                _consume_future(fut, *pending.pop(fut))
    finally:
        pool.shutdown(wait=False, cancel_futures=True)

    _progress_line(force_log=True)
    _sys.stdout.write('\n')
    elapsed = time.time() - start_time
    ok = stats['ok']
    logger.info(
        f"[{phase_label}] DONE {done} tiles. "
        f"land={ok} water={stats['water']} ocean={stats['ocean']} err={stats['error']} "
        f"nodata={stats['no_data']} noland={stats['no_land']} "
        f"avg_nodes={node_sum/max(ok,1):.0f} rate={done/max(elapsed,0.1):.2f}T/s elapsed={elapsed:.0f}s"
    )
    return stats


# ── Public API ─────────────────────────────────────────────────────

def _update_retry(lat, lon, result):
    """Record failures even when neither tile was created. Never flag offline checks."""
    path = Path(TILE_DIR) / ".retry" / f"{lon}_{lat}.retry"
    if result['status'] in ('error', 'no_data', 'no_land'):
        write_tile_binary(result['status'].encode('ascii'), path)
    elif path.exists():
        path.unlink(missing_ok=True)


def _cached_tile(lat, lon):
    """Only a complete, structurally valid pair counts as cached."""
    terrain, population = map(Path, _tile_paths(lat, lon))
    try:
        raw = terrain.read_bytes()
        pop = population.read_bytes()
    except FileNotFoundError:
        return {'status': 'no_data', 'nodes': 0}
    if (not valid_tile_blob(raw) or not valid_tile_blob(pop, population=True)
            or (raw == WATER_BYTE) != (pop == WATER_BYTE)):
        return {'status': 'no_data', 'nodes': 0, 'detail': 'invalid tile pair'}
    if raw == WATER_BYTE:
        return {'status': 'water', 'nodes': 0}
    return {'status': 'ok', 'nodes': len(unwrap_terrain_tile(raw)[0]) // 2}


def _local_ocean_check():
    """Never build a remote STAC index during planning or diagnostics."""
    land = _land_tile_cache if _land_tile_cache is not None else _load_land_tile_cache()
    trusted = land is not None and len(land) >= MIN_LAND_INDEX_TILES_TRUST
    return lambda lat, lon: trusted and (lat, lon) not in land


def _grid_tiles(lat_min, lat_max, lon_min, lon_max, split=None):
    lat_lo, lat_hi = sorted((float(lat_min), float(lat_max)))
    lon_lo, lon_hi = sorted((float(lon_min), float(lon_max)))
    if not all(map(math.isfinite, (lat_lo, lat_hi, lon_lo, lon_hi))):
        raise ValueError("Non-finite bounding box")
    if lat_lo == lat_hi or lon_lo == lon_hi:
        return []
    tiles = [(la, lo)
             for la in range(max(-90, math.floor(lat_lo)), min(90, math.ceil(lat_hi)))
             for lo in range(max(-180, math.floor(lon_lo)), min(180, math.ceil(lon_hi)))]
    if split:
        n, m = split
        tiles = tiles[m - 1::n]
    return tiles


def _plan_batch(tiles, phase, *, workers, max_conn, skip_existing, offline,
                dry_run, skip_ocean, no_data_water, idle_timeout_s):
    total = len(tiles)
    if offline or skip_existing:
        ocean = _local_ocean_check()
        pending = []
        counts = {'ok': 0, 'water': 0, 'no_data': 0}
        existing_dir = Path(TILE_DIR).is_dir()
        failures = {p.stem for p in (Path(TILE_DIR) / ".retry").glob("*.retry")}
        for lat, lon in tiles:
            status = _cached_tile(lat, lon)['status'] if existing_dir else 'no_data'
            counts[status] += 1
            if (not skip_existing or status == 'no_data' or f"{lon}_{lat}" in failures or
                    (status == 'water' and not ocean(lat, lon))):
                pending.append((lat, lon))
        if offline and not dry_run:
            logger.info("[OFFLINE] %s total=%d cached=%d water=%d missing/invalid=%d",
                        phase, total, counts['ok'], counts['water'], counts['no_data'])
            return counts
        tiles = pending
    logger.info("[%s] %s total=%d pending=%d skipped=%d",
                "DRY-RUN" if dry_run else "BAKE", phase, total, len(tiles), total - len(tiles))
    if dry_run or not tiles:
        return {'total': total, 'pending': len(tiles)}
    if phase == "GLOBAL":
        _rank_dem_sources_main()
    return _run_tile_batch(tiles, workers, max_conn, time.time(), phase,
                           no_data_water=no_data_water, idle_timeout_s=idle_timeout_s,
                           skip_ocean=skip_ocean)


def bake_region(lat_min, lat_max, lon_min, lon_max, offline=False,
                workers=16, max_conn=120, split=None, skip_existing=True,
                idle_timeout_s=None, skip_ocean=True, no_data_water=False, dry_run=False):
    return _plan_batch(_grid_tiles(lat_min, lat_max, lon_min, lon_max, split), "REGION",
                       workers=workers, max_conn=max_conn, skip_existing=skip_existing,
                       offline=offline, dry_run=dry_run, skip_ocean=skip_ocean,
                       no_data_water=no_data_water, idle_timeout_s=idle_timeout_s)


def bake_global(offline=False, workers=16, max_conn=120, split=None,
                skip_ocean=True, skip_existing=True, no_data_water=False, idle_timeout_s=None,
                dry_run=False):
    return _plan_batch(_grid_tiles(-90, 90, -180, 180, split), "GLOBAL",
                       workers=workers, max_conn=max_conn, skip_existing=skip_existing,
                       offline=offline, dry_run=dry_run, skip_ocean=skip_ocean,
                       no_data_water=no_data_water, idle_timeout_s=idle_timeout_s)


def retry_errors(workers=16, max_conn=120, idle_timeout_s=None, dry_run=False):
    from .io import _parse_tile_name
    td = Path(TILE_DIR)
    ocean = _local_ocean_check()
    coords = {_parse_tile_name(f) for ext in ("*.qtree", "*.pop") for f in td.glob(ext)}
    failures = {_parse_tile_name(f) for f in (td / ".retry").glob("*.retry")}
    errors = []
    for lat, lon in sorted((coords | failures) - {None}):
        status = _cached_tile(lat, lon)['status']
        if (lat, lon) in failures or status == 'no_data' or (status == 'water' and not ocean(lat, lon)):
            errors.append((lat, lon))
    logger.info("[RETRY] %s%d tiles", "[DRY-RUN] " if dry_run else "", len(errors))
    if errors and not dry_run:
        return _run_tile_batch(errors, workers, max_conn, time.time(), "RETRY",
                               idle_timeout_s=idle_timeout_s)


def _load_lonlat_file(path):
    p = Path(path)
    tiles = []
    with p.open(encoding="utf-8-sig") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            parts = [p.strip() for p in line.replace("\t", ",").replace(" ", ",").split(",") if p.strip()]
            if len(parts) < 2:
                continue
            try:
                lon, lat = int(parts[0]), int(parts[1])
            except ValueError:
                continue
            if not (-180 <= lon < 180 and -90 <= lat < 90):
                raise ValueError(f"Tile outside global grid: {lon},{lat}")
            tiles.append((lat, lon))
    return tiles


def rebake_from_lonlat_file(path, workers=16, max_conn=120, idle_timeout_s=None,
                            direct=False, start=0, limit=0, sleep_s=0.0,
                            manifest_path=None, skip_ocean=True,
                            no_data_water=False, dry_run=False, offline=False):
    """Re-bake tiles listed as lon,lat per line (same as geo_inspect validate --failed-list)."""
    p = Path(path)
    if not p.is_file():
        raise FileNotFoundError(path)
    tiles = _load_lonlat_file(p)
    if start > 0:
        tiles = tiles[int(start):]
    if limit > 0:
        tiles = tiles[:int(limit)]
    tiles = list(dict.fromkeys(tiles))
    if not tiles:
        logger.info("[REBAKE-LIST] No coordinates in file")
        return
    logger.info(f"[REBAKE-LIST] {len(tiles)} tiles from {path}")
    if dry_run or offline:
        return _plan_batch(tiles, "REBAKE-LIST", workers=workers, max_conn=max_conn,
                           skip_existing=False, offline=offline, dry_run=dry_run,
                           skip_ocean=skip_ocean, no_data_water=no_data_water,
                           idle_timeout_s=idle_timeout_s)
    if direct:
        return direct_rebake_tiles(
            tiles,
            workers=workers,
            max_conn=max_conn,
            sleep_s=sleep_s,
            manifest_path=manifest_path,
            skip_ocean=skip_ocean,
            no_data_water=no_data_water,
        )
    return _run_tile_batch(tiles, workers, max_conn, time.time(), "REBAKE-LIST",
                           no_data_water=no_data_water,
                           idle_timeout_s=idle_timeout_s,
                           skip_ocean=skip_ocean)


def direct_rebake_tiles(tile_list, workers=1, max_conn=32, sleep_s=0.0,
                        manifest_path=None, skip_ocean=True, no_data_water=False):
    """Threaded, per-tile rebake for long recoverable runs with jsonl progress."""
    total = len(tile_list)
    workers = max(1, int(workers))
    stats = {'ok': 0, 'water': 0, 'ocean': 0, 'no_data': 0, 'no_land': 0, 'error': 0}
    done = 0
    node_sum = 0.0
    dl_sum = 0.0
    qt_sum = 0.0
    last_progress_done = -1
    t0 = time.time()
    manifest_f = None
    if manifest_path:
        mp = Path(manifest_path)
        mp.parent.mkdir(parents=True, exist_ok=True)
        manifest_f = mp.open("a", encoding="utf-8")

    def _record(row):
        if manifest_f:
            manifest_f.write(json.dumps(row, ensure_ascii=False, sort_keys=True) + "\n")
            manifest_f.flush()

    def _run_one(idx, lat, lon):
        one_t0 = time.time()
        try:
            r = bake_tile(
                lat,
                lon,
                offline=False,
                max_conn=max_conn,
                skip_ocean=skip_ocean,
                no_data_water=no_data_water,
            )
            status = r.get("status", "error")
            detail = r.get("detail", "")
        except Exception as e:
            status = "error"
            detail = str(e)
            r = {}
        return {
            "idx": idx,
            "lat": lat,
            "lon": lon,
            "status": status,
            "detail": detail,
            "nodes": r.get("nodes", 0),
            "timings": r.get("timings", {}),
            "took": round(time.time() - one_t0, 3),
        }

    logger.info("[REBAKE-LIST] total=%d conn=%d workers=%d", total, max_conn, workers)

    def _progress_line(force=False):
        nonlocal last_progress_done
        elapsed = time.time() - t0
        rate = done / max(elapsed, 0.1)
        eta_sec = (total - done) / max(rate, 0.01)
        pct = (done / max(total, 1)) * 100.0
        bar_len = 30
        filled = int(bar_len * done / max(total, 1))
        bar = "#" * filled + "-" * (bar_len - filled)
        avg_nodes = node_sum / max(stats.get("ok", 0), 1)
        avg_dl = dl_sum / max(done, 1)
        avg_qt = qt_sum / max(stats.get("ok", 0), 1)
        eta_min = int(eta_sec // 60)
        eta_rem = int(eta_sec % 60)
        msg = (
            f"[REBAKE-LIST] [{bar}] {pct:.1f}% ({done}/{total}) "
            f"land={stats.get('ok',0)} water={stats.get('water',0)} ocean={stats.get('ocean',0)} "
            f"err={stats.get('error',0)} avg_nodes={avg_nodes:.0f} avg_dl={avg_dl:.1f}s "
            f"avg_qt={avg_qt:.1f}s {rate:.2f}T/s ETA:{eta_min}m{eta_rem:02d}s"
        )
        should_log = force or done % 5 == 0 or done == total
        if should_log and (force or done != last_progress_done):
            logger.info(msg)
            last_progress_done = done
    try:
        if workers == 1:
            for idx, (lat, lon) in enumerate(tile_list, start=1):
                row = _run_one(idx, lat, lon)
                done += 1
                stats[row["status"]] = stats.get(row["status"], 0) + 1
                t = row.get("timings", {})
                dl_sum += float(t.get("download", 0.0))
                qt_sum += float(t.get("quadtree", 0.0))
                if row["status"] == "ok":
                    node_sum += float(row.get("nodes", 0))
                _record(row)
                logger.info(
                    "[REBAKE-LIST] %d/%d %s_%s status=%s took=%.1fs detail=%s",
                    idx, total, lon, lat, row["status"], row["took"], row["detail"]
                )
                _progress_line()
                if sleep_s > 0:
                    time.sleep(float(sleep_s))
        else:
            with ThreadPoolExecutor(max_workers=workers) as pool:
                futs = [
                    pool.submit(_run_one, idx, lat, lon)
                    for idx, (lat, lon) in enumerate(tile_list, start=1)
                ]
                for fut in as_completed(futs):
                    row = fut.result()
                    done += 1
                    stats[row["status"]] = stats.get(row["status"], 0) + 1
                    t = row.get("timings", {})
                    dl_sum += float(t.get("download", 0.0))
                    qt_sum += float(t.get("quadtree", 0.0))
                    if row["status"] == "ok":
                        node_sum += float(row.get("nodes", 0))
                    _record(row)
                    logger.info(
                        "[REBAKE-LIST] %d/%d %s_%s status=%s took=%.1fs detail=%s",
                        done, total, row["lon"], row["lat"], row["status"], row["took"], row["detail"]
                    )
                    _progress_line()
    finally:
        if manifest_f:
            manifest_f.close()

    logger.info(
        "[REBAKE-LIST] done total=%d ok=%d water=%d ocean=%d no_data=%d no_land=%d error=%d elapsed=%.1fs",
        total, stats.get("ok", 0), stats.get("water", 0), stats.get("ocean", 0),
        stats.get("no_data", 0), stats.get("no_land", 0), stats.get("error", 0),
        time.time() - t0,
    )
    return stats


# ── Anomaly Detection & Fix ───────────────────────────────────────

def _scan_problem_tiles(pop_threshold=10.0, grid_size=3, min_hits=2):
    td = Path(TILE_DIR)
    if not td.exists(): return []
    g = max(1, int(grid_size))
    step = 1.0 / (g + 1)
    pts = [((r + 1) * step, (c + 1) * step) for r in range(g) for c in range(g)]
    problems = []
    ocean = _local_ocean_check()
    for qf in sorted(td.glob("*.qtree")):
        parts = qf.stem.split('_')
        if len(parts) != 2: continue
        try: lon, lat = int(parts[0]), int(parts[1])
        except ValueError: continue
        pp = td / f"{lon}_{lat}.pop"
        if not pp.exists(): continue
        try:
            with open(qf, 'rb') as f: traw = f.read()
            with open(pp, 'rb') as f: praw = f.read()
            tdata, tcodec = unwrap_terrain_tile(traw)
            pdata = praw[16:] if praw[:4] in (b'QTR5', b'QTR6') else praw
            tnav = navigate_qtr6 if tcodec == 'qtr6' else navigate_qtr5
            hits = water_hits = valid = 0
            for fl, flo in pts:
                tn = tnav(tdata, fl, flo) if len(tdata) > 1 else {'is_leaf': True, 'zone': ZONE_WATER}
                pn = navigate_qtr5_pop(pdata, fl, flo) if len(pdata) > 1 else None
                if not tn or not tn.get('is_leaf'): continue
                valid += 1
                if tn.get('zone') == ZONE_WATER:
                    water_hits += 1
                    if pn and (pn.get('pop_density', 0) >= pop_threshold or pn.get('urban_zone', 0) > 0):
                        hits += 1
            if hits >= max(1, int(min_hits)):
                problems.append((lat, lon))
            elif valid > 0 and water_hits >= valid and not ocean(lat, lon):
                problems.append((lat, lon))
        except Exception:
            continue
    return problems


def write_problem_tile_list(output_path, pop_threshold=10.0, grid_size=3,
                            min_hits=2, limit=0):
    tiles = _scan_problem_tiles(pop_threshold, grid_size, min_hits)
    if limit and limit > 0:
        tiles = tiles[:int(limit)]
    out = Path(output_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    with out.open("w", encoding="utf-8") as f:
        for lat, lon in tiles:
            f.write(f"{lon},{lat}\n")
    logger.info("[SCAN] Wrote %d problem tiles to %s", len(tiles), out)
    return tiles


def fix_population_zone_batch(pop_threshold=10.0, workers=8, max_conn=60,
                              max_rounds=2, sample_grid=3, min_hits=2,
                              max_tiles_per_round=500, idle_timeout_s=None, dry_run=False):
    total = failures = 0
    done = set()
    for rd in range(1, max(1, int(max_rounds)) + 1):
        tiles = [t for t in _scan_problem_tiles(pop_threshold, sample_grid, min_hits)
                 if t not in done]
        if not tiles:
            logger.info(f"[FIX-POP] Round {rd}: {'converged' if rd > 1 else 'no anomalies'}")
            break
        if max_tiles_per_round and len(tiles) > max_tiles_per_round:
            tiles = tiles[:max_tiles_per_round]
        logger.info(f"[FIX-POP] Round {rd}: {len(tiles)} problem tiles")
        if dry_run:
            logger.info("[DRY-RUN] %d tiles in first round", len(tiles))
            return tiles
        stats = _run_tile_batch(tiles, workers, max_conn, time.time(), f"FIX-R{rd}",
                                idle_timeout_s=idle_timeout_s)
        failures += stats['error']
        total += len(tiles)
        done.update(tiles)
    logger.info(f"[FIX-POP] Done. Total attempted: {total}")
    return {"error": failures}


def fix_coastal_batch(cities_json_path="data/global_cities.json", pop_threshold=10.0,
                      workers=8, max_conn=60, idle_timeout_s=None, dry_run=False):
    import json
    if cities_json_path == "data/global_cities.json" and not Path(cities_json_path).exists():
        cities_json_path = DATA_DIR / "global_cities.json"
    if not os.path.exists(cities_json_path):
        raise FileNotFoundError(cities_json_path)
    with open(cities_json_path, encoding='utf-8') as f:
        cities = json.load(f)
    problems = {}
    for city in cities:
        la, lo = city.get('la', 0), city.get('lo', 0)
        if la == 0 and lo == 0: continue
        lai, loi = int(np.floor(la)), int(np.floor(lo))
        tp = os.path.join(TILE_DIR, f"{loi}_{lai}.qtree")
        pp = os.path.join(TILE_DIR, f"{loi}_{lai}.pop")
        if not os.path.exists(tp): continue
        if not os.path.exists(pp): continue
        try:
            with open(tp, 'rb') as f: raw = f.read()
            td, tcodec = unwrap_terrain_tile(raw)
            frac = (la - lai, lo - loi)
            nav = navigate_qtr6 if tcodec == 'qtr6' else navigate_qtr5
            n = {'zone': ZONE_WATER} if td == WATER_BYTE else nav(td, *frac)
            if not n or n.get('zone') != ZONE_WATER: continue
            with open(pp, 'rb') as f: raw = f.read()
            pd = raw[16:] if raw[:4] in (b'QTR5', b'QTR6') else raw
            pn = navigate_qtr5_pop(pd, *frac)
            if pn and pn.get('pop_density', 0) > pop_threshold:
                problems.setdefault((lai, loi), []).append(city.get('n', '?'))
        except Exception:
            continue
    if not problems:
        logger.info("[FIX] No coastal city problems found")
        return
    logger.info(f"[FIX] Found {len(problems)} problem tiles")
    if dry_run:
        logger.info("[DRY-RUN] %d coastal tiles", len(problems))
        return list(problems)
    return _run_tile_batch(list(problems.keys()), workers, max_conn, time.time(), "FIX",
                    idle_timeout_s=idle_timeout_s)


# ── Open-Elevation Fallback ───────────────────────────────────────

def _download_open_elevation(lat, lon, max_conn=200):
    import asyncio

    async def _fetch(lat, lon, max_conn):
        import aiohttp
        res = 0.01
        lats = np.arange(lat, lat + 1 + res / 2, res)[::-1]  # north first
        lons = np.arange(lon, lon + 1 + res / 2, res)
        elev = np.zeros((len(lats), len(lons)), dtype=np.int16)
        locs = [{"latitude": float(la), "longitude": float(lo)} for la in lats for lo in lons]
        idx = [(i, j) for i in range(len(lats)) for j in range(len(lons))]
        bs = 150
        sem = asyncio.Semaphore(max_conn)

        async def batch(session, bi):
            s, e = bi * bs, min((bi + 1) * bs, len(locs))
            async with sem:
                for att in range(3):
                    try:
                        async with session.post(OPEN_ELEVATION_URL,
                                                json={"locations": locs[s:e]},
                                                timeout=aiohttp.ClientTimeout(total=30)) as r:
                            if r.status == 200:
                                for k, v in enumerate((await r.json()).get('results', [])):
                                    if k < e - s:
                                        i, j = idx[s + k]
                                        elev[i, j] = int(v.get('elevation', 0))
                                return
                            if r.status == 429: await asyncio.sleep(2 ** att)
                    except Exception:
                        await asyncio.sleep(1)

        async with aiohttp.ClientSession() as session:
            await asyncio.gather(*(batch(session, i)
                                   for i in range((len(locs) + bs - 1) // bs)))
        return elev

    try:
        loop = asyncio.get_event_loop()
        if loop.is_running():
            import concurrent.futures
            with concurrent.futures.ThreadPoolExecutor() as pool:
                return pool.submit(asyncio.run, _fetch(lat, lon, max_conn)).result()
        return loop.run_until_complete(_fetch(lat, lon, max_conn))
    except RuntimeError:
        return asyncio.run(_fetch(lat, lon, max_conn))


# ── CLI Helpers ────────────────────────────────────────────────────

def _parse_split_arg(s):
    parts = s.split('/')
    if len(parts) != 2: raise ValueError("Format: N/M")
    n, m = int(parts[0]), int(parts[1])
    if n < 1 or m < 1 or m > n: raise ValueError(f"Invalid: N={n}, M={m}")
    return (n, m)
