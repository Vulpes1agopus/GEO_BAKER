"""
Core: constants, encoding, quadtree

QTR terrain format: QTR6 is current; legacy QTR5 remains readable
- Terrain leaf: [1b is_leaf=1][11b elevation][2b gradient][2b zone]
- Pop leaf:     [1b is_leaf=1][12b pop_density][3b urban_type]
- Branch:       [1b is_leaf=0][15b subtree_size]

QTR5 elevation is unsigned. QTR6 keeps the same 16-bit node layout but
uses a signed 11-bit elevation code so negative land elevations survive.
"""

import math
import struct
import os
import tempfile
from contextlib import contextmanager
from pathlib import Path

import numpy as np

# ── Constants ──────────────────────────────────────────────────────

# Source checkouts keep assets at the repository root. Wheels include
# them under geo_baker_pkg/data so installed CLI tools work from any cwd.
DATA_DIR = Path(__file__).resolve().parent / "data"
if not DATA_DIR.is_dir():
    DATA_DIR = DATA_DIR.parent.parent / "data"

TILE_DIR = os.environ.get("GEO_BAKER_TILE_DIR", "tiles")
LOG_FILE = os.environ.get("GEO_BAKER_LOG_FILE", "logs/bake.log")

ZONE_WATER, ZONE_NATURAL, ZONE_FOREST, ZONE_HARSH = 0, 1, 2, 3
ZONE_NAMES = {0: "Water", 1: "Natural", 2: "Forest", 3: "Harsh"}
ZONE_BUILD_COST = {0: 99.0, 1: 1.0, 2: 1.5, 3: 6.0}
ESA_TO_ZONE = {
    0: 0, 10: 2, 20: 1, 30: 1, 40: 1, 50: 1, 60: 1,
    70: 3, 80: 0, 90: 3, 95: 3, 100: 1,
}

GRADIENT_FLAT, GRADIENT_GENTLE, GRADIENT_STEEP, GRADIENT_CLIFF = 0, 1, 2, 3
GRADIENT_NAMES = {0: "Flat", 1: "Gentle", 2: "Steep", 3: "Cliff"}
GRADIENT_THRESHOLDS = [10, 50, 200]

URBAN_NONE, URBAN_RESIDENTIAL, URBAN_COMMERCIAL = 0, 1, 2
URBAN_INDUSTRIAL, URBAN_MIXED, URBAN_INSTITUTIONAL = 3, 4, 5
URBAN_NAMES = {
    0: "Uninhabited", 1: "Residential", 2: "Commercial",
    3: "Industrial", 4: "Mixed", 5: "Institutional", 6: "Reserved", 7: "Reserved",
}
URBAN_BUILD_COST = {0: 1.0, 1: 1.2, 2: 3.0, 3: 2.0, 4: 2.5, 5: 2.0, 6: 1.0, 7: 1.0}
ESA_URBAN_CLASS = 50
ESA_WATER_CLASS = 80

_POP_LOG_SCALE = 355.7
_POP_LOG_MAX = 4095
_POP_NOISE_FLOOR = 1.0

MAX_NODES = 30000
# Shallower forced subdivision → fewer nodes before adaptive rules kick in (was 3/4, hit MAX often).
FORCE_DEPTH_TERRAIN = 2
FORCE_DEPTH_POP = 3
TARGET_SIZE = 1024
# Terrain split gates.  Elevation split uses robust percentiles so single
# DEM spikes/interpolation noise do not consume an entire tile budget.
TERRAIN_ROBUST_ERROR_M = 24.0
TERRAIN_STD_MIN_M = 6.0
_WATER_ZONE_MIX_MINORITY = 0.001
_ZONE_MIX_MINORITY = 0.10
_COASTAL_POP_PX = 10.0
_POP_VAR = 16.0
_POP_HOTSPOT_DELTA = 25.0
_POP_HOTSPOT_RATIO = 3.0

STAC_PC = "https://planetarycomputer.microsoft.com/api/stac/v1"
STAC_E84 = "https://earth-search.aws.element84.com/v1"
OPEN_ELEVATION_URL = "https://api.open-elevation.com/api/v1/lookup"
WORLDPOP_ARCGIS_URL = (
    "https://worldpop.arcgis.com/arcgis/rest/services/"
    "WorldPop_Population_Density_1km/ImageServer/exportImage"
)
OVERPASS_ENDPOINTS = [
    "https://overpass.kumi.systems/api/interpreter",
    "https://lz4.overpass-api.de/api/interpreter",
    "https://z.overpass-api.de/api/interpreter",
]

_GPK_MAGIC = b"GPK3"
_POP_MAGIC = b"GPOP"
QTR5_TILE_MAGIC = b"QTR5"
QTR6_TILE_MAGIC = b"QTR6"
TILE_HEADER_SIZE = 16
DEFAULT_TERRAIN_CODEC = os.environ.get("GEO_BAKER_TERRAIN_CODEC", "qtr6").lower()
_GPK_HEADER_SIZE = 32
_GPK_GRID_W, _GPK_GRID_H = 360, 180
_GPK_INDEX_SIZE = _GPK_GRID_W * _GPK_GRID_H * 16
MAX_PACK_SIZE_MB = 1024


# ── Encoding ───────────────────────────────────────────────────────
# QTR5 elevation: unsigned 11-bit piecewise-linear
# 0-511m@1m, 512-1535m@2m, 1536-3583m@4m, 3584-8190m@8m

def encode_elevation_qtr5(meters):
    m = max(0, min(8190, int(round(meters))))
    if m <= 511: return m
    if m <= 1535: return 512 + (m - 512) // 2
    if m <= 3583: return 1024 + (m - 1536) // 4
    return 1536 + min(511, (m - 3584) // 8)


def decode_elevation_qtr5(s):
    s = max(0, min(2047, int(s)))
    if s <= 511: return s
    if s <= 1023: return 512 + (s - 512) * 2
    if s <= 1535: return 1536 + (s - 1024) * 4
    return 3584 + (s - 1536) * 8


# QTR6 elevation: signed 11-bit piecewise-linear.  The 16-bit terrain
# node layout is unchanged; only the elevation codebook changes.
def encode_elevation_qtr6(meters):
    m = max(-512, min(8176, int(round(meters))))
    if m < 0:
        return max(0, min(127, int(round((m + 512) / 4.0))))
    if m <= 511:
        return 128 + m
    if m <= 1535:
        return 640 + (m - 512) // 2
    if m <= 3583:
        return 1152 + (m - 1536) // 4
    return 1664 + min(383, (m - 3584) // 12)


def decode_elevation_qtr6(s):
    s = max(0, min(2047, int(s)))
    if s <= 127:
        return -512 + s * 4
    if s <= 639:
        return s - 128
    if s <= 1151:
        return 512 + (s - 640) * 2
    if s <= 1663:
        return 1536 + (s - 1152) * 4
    return 3584 + (s - 1664) * 12


# Backward-compatible names keep QTR5 semantics for old callers/tests.
encode_elevation = encode_elevation_qtr5
decode_elevation = decode_elevation_qtr5


def encode_pop_density(d):
    return 0 if d <= 0 else max(1, min(_POP_LOG_MAX, int(math.log1p(d) * _POP_LOG_SCALE)))


def decode_pop_density(e):
    return 0 if e <= 0 else max(1, round(math.expm1(e / _POP_LOG_SCALE)))


def compute_gradient_level(data):
    if data.size < 4:
        return GRADIENT_FLAT
    a = np.asarray(data, dtype=np.float32)
    g = float(max(np.max(np.abs(a[1:] - a[:-1])), np.max(np.abs(a[:, 1:] - a[:, :-1]))))
    for i, t in enumerate(GRADIENT_THRESHOLDS):
        if g < t: return i
    return GRADIENT_CLIFF


def _precompute_grad_img(dem):
    """Max per-pixel gradient image (one-time per tile, ~5ms at 1024x1024).

    Each pixel stores the maximum of its horizontal and vertical differences
    with neighbours.  Per-leaf gradient lookup becomes float(subview.max()),
    replacing per-leaf compute_gradient_level which allocates 4 tmp arrays.
    """
    a = dem.astype(np.float32)
    gy = np.abs(a[1:, :] - a[:-1, :])
    gx = np.abs(a[:, 1:] - a[:, :-1])
    g = np.zeros_like(a)
    g[:-1, :] = np.maximum(g[:-1, :], gy)
    g[1:,  :] = np.maximum(g[1:,  :], gy)
    g[:,  :-1] = np.maximum(g[:,  :-1], gx)
    g[:,  1:] = np.maximum(g[:,  1:],  gx)
    return g


def _grad_level_from_img(grad_sub):
    g = float(grad_sub.max()) if grad_sub.size > 0 else 0.0
    for i, t in enumerate(GRADIENT_THRESHOLDS):
        if g < t:
            return i
    return GRADIENT_CLIFF


# ── 16-bit Node Codec ─────────────────────────────────────────────

def _pack_terrain_leaf(elev_code, zone, gradient=0):
    return struct.pack('<H', (1 << 15) | ((max(0, min(2047, int(elev_code)))) << 4)
                       | (max(0, min(3, int(gradient))) << 2)
                       | max(0, min(3, int(zone))))


def encode_leaf_node_16(elev_m, zone, gradient=0):
    return _pack_terrain_leaf(encode_elevation_qtr5(elev_m), zone, gradient)


def encode_leaf_node_qtr6(elev_m, zone, gradient=0):
    return _pack_terrain_leaf(encode_elevation_qtr6(elev_m), zone, gradient)


def encode_branch_node_16(subtree_size):
    return struct.pack('<H', max(0, min(0x7FFF, int(subtree_size))))


def _decode_terrain_node(raw, decode_elev_fn, codec):
    v = struct.unpack('<H', raw)[0]
    if v >> 15:
        es = (v >> 4) & 0x7FF
        return {'is_leaf': True, 'elevation': decode_elev_fn(es),
                'elevation_stored': es, 'elevation_codec': codec,
                'gradient_level': (v >> 2) & 3, 'zone': v & 3}
    return {'is_leaf': False, 'subtree_size': v & 0x7FFF}


def decode_node_16(raw):
    return _decode_terrain_node(raw, decode_elevation_qtr5, 'qtr5')


def decode_node_qtr6(raw):
    return _decode_terrain_node(raw, decode_elevation_qtr6, 'qtr6')


def encode_pop_leaf_node(density, urban):
    p = max(0, min(0xFFF, encode_pop_density(density)))
    return struct.pack('<H', (1 << 15) | (p << 3) | max(0, min(7, int(urban))))


def decode_pop_leaf_node(raw):
    v = struct.unpack('<H', raw)[0]
    if v >> 15:
        ps = (v >> 3) & 0xFFF
        return {'is_leaf': True, 'pop_density': decode_pop_density(ps),
                'pop_stored': ps, 'urban_zone': v & 7}
    return {'is_leaf': False, 'subtree_size': v & 0x7FFF}


def encode_water_tile():
    return b'\xff'


WATER_BYTE = encode_water_tile()


def terrain_tile_header(codec=DEFAULT_TERRAIN_CODEC):
    magic = QTR6_TILE_MAGIC if codec == 'qtr6' else QTR5_TILE_MAGIC
    return magic + struct.pack('<HHII', 1, 0, 0, 0)


def wrap_terrain_tile(raw, codec=DEFAULT_TERRAIN_CODEC):
    if codec == 'raw' or raw == WATER_BYTE:
        return raw
    if len(raw) >= TILE_HEADER_SIZE and raw[:4] in (QTR5_TILE_MAGIC, QTR6_TILE_MAGIC):
        return raw
    return terrain_tile_header(codec) + raw


def unwrap_terrain_tile(raw):
    if len(raw) >= TILE_HEADER_SIZE and raw[:4] in (QTR5_TILE_MAGIC, QTR6_TILE_MAGIC):
        codec = 'qtr6' if raw[:4] == QTR6_TILE_MAGIC else 'qtr5'
        return raw[TILE_HEADER_SIZE:], codec
    return raw, 'qtr5'


# ── Quadtree Builder (unified) ─────────────────────────────────────

def _quad_split(arrays):
    quads = [[], [], [], []]
    for arr in arrays:
        if arr is None:
            for q in quads:
                q.append(None)
        else:
            my, mx = arr.shape[0] // 2, arr.shape[1] // 2
            quads[0].append(arr[:my, :mx])
            quads[1].append(arr[:my, mx:])
            quads[2].append(arr[my:, :mx])
            quads[3].append(arr[my:, mx:])
    return quads


def _build_quadtree(arrays, should_split_fn, emit_leaf_fn,
                    max_depth=9, max_nodes=MAX_NODES, force_depth=3, stats=None):
    """Build adaptive quadtree. Always produces valid structure (no holes)."""
    nodes = []

    def _stat(key, amount=1):
        if stats is not None:
            stats[key] = int(stats.get(key, 0)) + int(amount)

    def _rec(arrs, depth, budget):
        if depth >= max_depth or arrs[0].shape[0] <= 2 or arrs[0].shape[1] <= 2 or budget < 5:
            if budget < 5:
                _stat('budget_stop')
            emit_leaf_fn(arrs, nodes)
            return 1
        bp = len(nodes)
        nodes.append(b'\x00\x00')
        total = 1
        quads = _quad_split(arrs)
        decisions = [
            should_split_fn(q, depth, budget, depth < force_depth)
            for q in quads
        ]
        remaining_budget = max(0, budget - 1)
        for i, q in enumerate(quads):
            reserve_for_later = len(quads) - i - 1
            if remaining_budget <= reserve_for_later:
                break

            if decisions[i]:
                remaining_split = max(1, sum(1 for d in decisions[i:] if d))
                extra = max(0, remaining_budget - (len(quads) - i))
                alloc = 1 + extra // remaining_split
                alloc = max(1, min(alloc, remaining_budget - reserve_for_later))
            else:
                alloc = 1

            if decisions[i] and alloc >= 5:
                used = _rec(q, depth + 1, alloc)
            else:
                if decisions[i]:
                    _stat('budget_stop')
                emit_leaf_fn(q, nodes)
                used = 1
            total += used
            remaining_budget -= used
        nodes[bp] = encode_branch_node_16(total)
        return total

    _rec(arrays, 0, min(max_nodes, 0x7FFF))
    return b''.join(nodes)


def _terrain_error_threshold(depth):
    if depth <= 5:
        return TERRAIN_ROBUST_ERROR_M
    if depth == 6:
        return 32.0
    if depth == 7:
        return 40.0
    return 48.0


def _land_zone_mix_threshold(depth):
    if depth <= 2:
        return _ZONE_MIX_MINORITY
    if depth == 3:
        return 0.45
    return 1.0


def _elevation_needs_split(data, depth=0):
    a = np.asarray(data, dtype=np.float32)
    if a.size <= 4:
        return False
    std = float(a.std())
    if std < TERRAIN_STD_MIN_M:
        return False
    p02, median, p98 = np.percentile(a, [2.0, 50.0, 98.0])
    robust_error = max(abs(float(p02) - float(median)), abs(float(p98) - float(median)))
    return robust_error >= _terrain_error_threshold(depth)


def _zone_needs_split(zone_data, water_threshold=_WATER_ZONE_MIX_MINORITY,
                      land_threshold=_ZONE_MIX_MINORITY):
    counts = np.bincount(zone_data.ravel().astype(int), minlength=4)
    total = int(zone_data.size)
    if total <= 0 or np.count_nonzero(counts) <= 1:
        return False
    minority = total - int(counts.max())
    threshold = water_threshold if (counts[ZONE_WATER] > 0 and counts[ZONE_WATER] < total) else land_threshold
    return (minority / float(total)) >= threshold


def _init_terrain_split_stats(stats):
    if stats is not None:
        for key in ('forced', 'split_zone_water', 'split_zone_land', 'split_elevation',
                    'leaf', 'budget_stop', 'depth_stop'):
            stats.setdefault(key, 0)


def build_adaptive_tree(dem, zone, pop=None, max_depth=9,
                        max_nodes=MAX_NODES, force_depth=FORCE_DEPTH_TERRAIN,
                        codec=DEFAULT_TERRAIN_CODEC, stats=None):
    _init_terrain_split_stats(stats)
    # Precompute gradient image once — avoids 4 tmp array allocs per leaf
    grad_img = _precompute_grad_img(dem)
    pop_arr = pop  # may be None

    def _stat(key, amount=1):
        if stats is not None:
            stats[key] = int(stats.get(key, 0)) + int(amount)

    # arrays layout: [dem, zone, pop_or_None, grad_img]
    # grad_img is always arrs[3]; pop is arrs[2] (may be None via _quad_split)
    def _split(arrs, depth, budget, forced):
        if budget <= 1:
            _stat('budget_stop')
            return False
        if forced:
            _stat('forced')
            return True
        if depth >= max_depth:
            _stat('depth_stop')
            return False
        d, z = arrs[0], arrs[1]
        wc = int(np.count_nonzero(z == ZONE_WATER))
        if wc == z.size:
            p = arrs[2]
            if p is not None and np.any(p > _COASTAL_POP_PX) and _elevation_needs_split(d, depth):
                _stat('split_elevation')
                return True
            return False
        if wc > 0 and _zone_needs_split(z):
            _stat('split_zone_water')
            return True
        if wc == 0 and _zone_needs_split(z, land_threshold=_land_zone_mix_threshold(depth)):
            _stat('split_zone_land')
            return True
        if _elevation_needs_split(d, depth):
            _stat('split_elevation')
            return True
        return False

    def _leaf(arrs, nodes):
        d, z, _, gi = arrs
        zv = int(np.argmax(np.bincount(z.ravel().astype(int))))
        # Zone cleanup has already happened before tree building.  Do not infer
        # land from positive elevation here: high-altitude lakes and rivers are
        # still water, and DEM can be positive over inland water surfaces.
        me = 0.0 if zv == ZONE_WATER else float(d.mean())
        encoder = encode_leaf_node_qtr6 if codec == 'qtr6' else encode_leaf_node_16
        nodes.append(encoder(me, zv, _grad_level_from_img(gi)))
        _stat('leaf')

    arrays = [dem, zone, pop_arr, grad_img]
    return _build_quadtree(arrays, _split, _leaf, max_depth, max_nodes, force_depth, stats=stats)


def build_adaptive_pop_tree(pop, urban, max_depth=9,
                            max_nodes=MAX_NODES, force_depth=FORCE_DEPTH_POP):
    def _split(arrs, depth, budget, forced):
        if budget <= 1 or depth >= max_depth: return False
        if not np.any(arrs[0] > _POP_NOISE_FLOOR): return False
        if forced: return True
        u = arrs[1]
        if u is not None and len(np.unique(u[u > 0])) > 1: return True
        p = arrs[0]
        mean_pop = float(p.mean())
        max_pop = float(p.max())
        if max_pop >= max(mean_pop * _POP_HOTSPOT_RATIO, mean_pop + _POP_HOTSPOT_DELTA):
            return True
        return float(p.var()) >= _POP_VAR

    def _leaf(arrs, nodes):
        mp = float(arrs[0].mean())
        u = arrs[1]
        if u is not None:
            uv = int(np.argmax(np.bincount(u.ravel().astype(int))))
            if uv == 0:
                uv = URBAN_COMMERCIAL if mp > 5000 else (URBAN_RESIDENTIAL if mp > 10 else 0)
        else:
            uv = URBAN_COMMERCIAL if mp > 5000 else (URBAN_RESIDENTIAL if mp > 10 else 0)
        nodes.append(encode_pop_leaf_node(mp, uv))

    return _build_quadtree([pop, urban], _split, _leaf, max_depth, max_nodes, force_depth)


# ── Navigation (unified) ──────────────────────────────────────────

def _navigate(nodes_raw, frac_lat, frac_lon, decode_fn):
    nc = len(nodes_raw) // 2
    if nc < 1 or len(nodes_raw) % 2:
        return None
    if nc > 1 and struct.unpack_from('<H', nodes_raw)[0] != nc:
        return None
    pos, end = 0, nc
    for _ in range(20):
        if pos >= end:
            return None
        # Only the selected leaf needs a decoded dict. Sibling jumps use
        # the common 16-bit layout of terrain and population trees.
        word = struct.unpack_from('<H', nodes_raw, pos * 2)[0]
        if word & 0x8000:
            return decode_fn(nodes_raw[pos * 2:pos * 2 + 2])
        if word < 5 or word % 4 != 1 or pos + word > end:
            return None
        end = pos + word
        pos += 1
        q = (1 if frac_lon >= 0.5 else 0) + (2 if frac_lat < 0.5 else 0)
        for _ in range(q):
            if pos >= end:
                return None
            sibling = struct.unpack_from('<H', nodes_raw, pos * 2)[0]
            if sibling & 0x8000:
                pos += 1
            elif sibling >= 5 and sibling % 4 == 1:
                pos += sibling
            else:
                return None
        frac_lat = (frac_lat % 0.5) * 2
        frac_lon = (frac_lon % 0.5) * 2
    return None


def navigate_qtr5(nodes_raw, frac_lat, frac_lon):
    return _navigate(nodes_raw, frac_lat, frac_lon, decode_node_16)


def navigate_qtr6(nodes_raw, frac_lat, frac_lon):
    return _navigate(nodes_raw, frac_lat, frac_lon, decode_node_qtr6)


def navigate_qtr5_pop(nodes_raw, frac_lat, frac_lon):
    return _navigate(nodes_raw, frac_lat, frac_lon, decode_pop_leaf_node)


# ── Tile I/O & Verification ───────────────────────────────────────

@contextmanager
def atomic_output(path):
    """Publish only a fully written file, on the same filesystem."""
    dest = Path(path)
    dest.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=dest.parent, suffix=".tmp", delete=False) as f:
        tmp = Path(f.name)
        try:
            yield f
            f.close()
            tmp.replace(dest)
        finally:
            f.close()
            tmp.unlink(missing_ok=True)


def write_tile_binary(data, path):
    with atomic_output(path) as f:
        f.write(data)


write_pop_tile_binary = write_tile_binary


def write_water_tile(path):
    write_tile_binary(WATER_BYTE, path)


def verify_tile(tile_data, decode_fn):
    """Check the entire DFS tree, including all four children of each branch."""
    # Both codecs have the same leaf flag and 15-bit subtree length. Validate
    # structure without allocating a decoded dict for every leaf.
    n = len(tile_data) // 2
    if not n or n > 0x7fff or len(tile_data) % 2:
        return False
    if n == 1:
        return bool(decode_fn(tile_data)['is_leaf'])
    if n % 4 != 1:
        return False
    nodes = np.frombuffer(tile_data, dtype='<u2')
    branches = np.flatnonzero(nodes < 0x8000)
    if len(branches) != (n - 1) // 4 or int(nodes[0]) != n:
        return False
    # Each jump skips one complete child. Requiring all child spans to be
    # positive and the four jumps to match the stored size proves nesting.
    sizes = np.where(nodes < 0x8000, nodes, 1)
    if np.any(sizes[branches] < 5):
        return False
    ends = branches + 1
    for _ in range(4):
        if np.any(ends >= n):
            return False
        ends += sizes[ends]
    return bool(np.all(ends == branches + sizes[branches]))


def valid_tile_blob(raw, population=False):
    if raw == WATER_BYTE:
        return True
    payload, codec = unwrap_terrain_tile(raw)
    decode = decode_node_qtr6 if codec == 'qtr6' else decode_node_16
    return verify_tile(payload, decode_pop_leaf_node if population else decode)


# ── Backward Compatibility ────────────────────────────────────────

GLOBAL_GPK = "data/global.gpk"
MAX_NODES_TERRAIN = MAX_NODES
MAX_NODES_POP = MAX_NODES
STAC_CDSE = "https://stac.dataspace.copernicus.eu/v1"
