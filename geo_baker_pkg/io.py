"""
读写：打包 + 查询 / I/O: packing + querying

GeoPack格式: zstd压缩, 360×180网格索引, O(1)随机访问
瓦片查询: 从独立瓦片文件或.dat包查询
"""

import json
from collections import OrderedDict
from contextlib import ExitStack
import os
import struct
import logging
from pathlib import Path

from functools import lru_cache
from math import floor

from .core import (
    TILE_DIR, _GPK_MAGIC, _POP_MAGIC,
    _GPK_HEADER_SIZE, _GPK_GRID_W, _GPK_GRID_H, _GPK_INDEX_SIZE,
    MAX_PACK_SIZE_MB,
    ZONE_WATER, ZONE_NAMES, URBAN_NAMES, GRADIENT_NAMES,
    WATER_BYTE, atomic_output, valid_tile_blob,
    navigate_qtr5, navigate_qtr6, navigate_qtr5_pop, unwrap_terrain_tile,
)

logger = logging.getLogger('geo_baker')

_SHARD_MAGIC = b"GSH1"
_SHARD_VERSION = 1
_SHARD_KIND_TERRAIN = 1
_SHARD_KIND_POP = 2
_SHARD_HEADER = struct.Struct("<4sHHhhHHIIIII")
_SHARD_INDEX_ENTRY_SIZE = 8


# ═══════════════════════════════════════════════════════════════════
# 打包 / Packing
# ═══════════════════════════════════════════════════════════════════

_HEADER = struct.Struct("<4sHIIIIIIH")
_ENTRY = struct.Struct("<QQ")
_DATA_START = _GPK_HEADER_SIZE + _GPK_INDEX_SIZE
_GRID_SIZE = _GPK_GRID_W * _GPK_GRID_H


def _gpk_tile_index(lat, lon):
    if not (-90 <= lat < 90 and -180 <= lon < 180):
        raise ValueError(f"Tile outside global grid: {lon},{lat}")
    return (lat + 90) * _GPK_GRID_W + (lon + 180)


def _compressor():
    try:
        import zstandard as zstd
    except ImportError:
        logger.warning("[PACK] zstandard not installed, writing uncompressed tiles")
        return None
    return zstd.ZstdCompressor(level=9)


def _tile_files(pattern):
    files = {}
    for path in sorted(Path(TILE_DIR).glob(pattern)):
        coord = _parse_tile_name(path)
        if coord is None:
            logger.warning("[PACK] Invalid tile name: %s", path)
            continue
        idx = _gpk_tile_index(*coord)
        if idx in files:
            raise ValueError(f"Duplicate tile: {path} and {files[idx]}")
        files[idx] = path
    if not files:
        raise FileNotFoundError(f"No valid {pattern} tiles in {TILE_DIR}")
    return files


def _write_pack(output_path, magic, files, sources=(), max_size_mb=MAX_PACK_SIZE_MB):
    """Overlay loose tiles on packs in priority order. Stream blobs in grid order."""
    index = bytearray(_GPK_INDEX_SIZE)
    count = raw_size = changed = 0
    with atomic_output(output_path) as out, ExitStack() as stack:
        # Close source handles before atomic replace, including in-place updates on Windows.
        readers = [stack.enter_context(GeoPackReader(p)) for p in sources]
        if any(r.magic != magic for r in readers):
            raise ValueError("Cannot combine terrain and population packs")
        compressor = _compressor() if not readers or readers[0].use_zstd else None
        flags = int(compressor is not None)
        out.seek(_DATA_START)
        for idx in range(_GRID_SIZE):
            old = encoded = None
            for reader in readers:
                blob = reader._read_encoded(idx)
                if blob is not None:
                    old = reader._decode(blob)
                    if reader.flags == flags:
                        encoded = blob
                    break
            if idx in files:
                raw = files[idx].read_bytes()
                if old != raw:
                    encoded = None
                    changed += 1
            elif old is not None:
                raw = old
            else:
                continue
            if not valid_tile_blob(raw, population=magic == _POP_MAGIC):
                raise ValueError(f"Invalid tile: {files.get(idx, idx)}")
            if encoded is None:
                encoded = compressor.compress(raw) if compressor else raw
            _ENTRY.pack_into(index, idx * _ENTRY.size, out.tell() - _DATA_START, len(encoded))
            out.write(encoded)
            raw_size += len(raw)
            count += 1
        size = out.tell()
        out.seek(0)
        out.write(_HEADER.pack(magic, 2, _GPK_GRID_W, _GPK_GRID_H, count,
                               size - _DATA_START, raw_size, flags, 0))
        out.write(index)
    if size > max_size_mb * 1024 * 1024:
        logger.warning("[PACK] Output exceeds %s MB", max_size_mb)
    logger.info("[PACK] %s: %d tiles, %d added/changed, %.2f MB",
                output_path, count, changed, size / 1024 / 1024)


def _pack_tiles_inner(output_path, magic, glob_pattern):
    _write_pack(output_path, magic, _tile_files(glob_pattern))


def pack_tiles(output_path="terrain.dat"):
    _pack_tiles_inner(output_path, _GPK_MAGIC, "*.qtree")


def pack_population(output_path="population.dat"):
    _pack_tiles_inner(output_path, _POP_MAGIC, "*.pop")


def _parse_tile_name(path):
    parts = path.stem.split('_')
    if len(parts) != 2:
        return None
    try:
        lon, lat = int(parts[0]), int(parts[1])
    except ValueError:
        return None
    if not (-180 <= lon < 180 and -90 <= lat < 90):
        return None
    return lat, lon


def _shard_origin(lat, lon, shard_degrees):
    size = max(1, int(shard_degrees))
    lon_min = -180 + ((lon + 180) // size) * size
    lat_min = -90 + ((lat + 90) // size) * size
    return int(lat_min), int(lon_min)


def _shard_local_index(lat, lon, lat_min, lon_min, tile_w):
    return (lat - lat_min) * tile_w + (lon - lon_min)


def _pack_shards_inner(output_dir, glob_pattern, prefix, kind, shard_degrees=10):
    size = max(1, int(shard_degrees))
    out_dir = Path(output_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    groups = {}
    for idx, tf in _tile_files(glob_pattern).items():
        lat, lon = divmod(idx, _GPK_GRID_W)
        lat, lon = lat - 90, lon - 180
        groups.setdefault(_shard_origin(lat, lon, size), []).append((lat, lon, tf))
    zstd_cctx = _compressor()

    entries = []
    for (lat_min, lon_min), files in sorted(groups.items()):
        tile_w = min(size, 180 - lon_min)
        tile_h = min(size, 90 - lat_min)
        index = bytearray(tile_w * tile_h * _SHARD_INDEX_ENTRY_SIZE)
        data = bytearray()
        raw_size = 0
        count = 0
        for lat, lon, tf in files:
            blob = tf.read_bytes()
            if not valid_tile_blob(blob, population=kind == _SHARD_KIND_POP):
                raise ValueError(f"Invalid tile: {tf}")
            raw_size += len(blob)
            if zstd_cctx is not None:
                blob = zstd_cctx.compress(blob)
            local_idx = _shard_local_index(lat, lon, lat_min, lon_min, tile_w)
            if local_idx < 0 or local_idx >= tile_w * tile_h:
                continue
            if len(data) > 0xFFFFFFFF or len(blob) > 0xFFFFFFFF:
                raise ValueError("Shard offsets exceed 32-bit range; reduce shard size")
            struct.pack_into("<II", index, local_idx * _SHARD_INDEX_ENTRY_SIZE, len(data), len(blob))
            data.extend(blob)
            count += 1
        flags = 1 if zstd_cctx is not None else 0
        name = f"{prefix}_{lon_min:+04d}_{lat_min:+03d}.gsh"
        path = out_dir / name
        header = _SHARD_HEADER.pack(
            _SHARD_MAGIC, _SHARD_VERSION, kind, lon_min, lat_min, tile_w, tile_h,
            count, len(index), len(data), raw_size, flags,
        )
        with atomic_output(path) as f:
            f.write(header)
            f.write(index)
            f.write(data)
        entries.append({
            "path": name,
            "kind": "terrain" if kind == _SHARD_KIND_TERRAIN else "population",
            "lon_min": lon_min,
            "lat_min": lat_min,
            "tile_w": tile_w,
            "tile_h": tile_h,
            "tile_count": count,
            "index_bytes": len(index),
            "data_bytes": len(data),
            "raw_bytes": raw_size,
            "file_bytes": path.stat().st_size,
            "compression": "zstd-per-tile" if flags else "none",
        })
    return entries


def pack_shards(output_dir="shards", shard_degrees=10, include_population=True):
    """Pack tiles into small geographic shards for lazy game-side loading."""
    entries = []
    entries.extend(_pack_shards_inner(output_dir, "*.qtree", "terrain", _SHARD_KIND_TERRAIN, shard_degrees))
    if include_population and any(Path(TILE_DIR).glob("*.pop")):
        entries.extend(_pack_shards_inner(output_dir, "*.pop", "population", _SHARD_KIND_POP, shard_degrees))
    manifest = {
        "format": "GeoShard",
        "version": _SHARD_VERSION,
        "shard_degrees": max(1, int(shard_degrees)),
        "header_bytes": _SHARD_HEADER.size,
        "index_entry_bytes": _SHARD_INDEX_ENTRY_SIZE,
        "compression": entries[0]["compression"],
        "global_grid": {"lon_min": -180, "lat_min": -90, "width": 360, "height": 180},
        "shards": entries,
    }
    out_dir = Path(output_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    manifest_path = out_dir / "manifest.json"
    with atomic_output(manifest_path) as f:
        f.write(json.dumps(manifest, ensure_ascii=False, indent=2, sort_keys=True).encode("utf-8"))
    total_bytes = sum(e["file_bytes"] for e in entries)
    logger.info(
        "[SHARD-PACK] %d shards, %.2f MB total → %s",
        len(entries),
        total_bytes / 1024 / 1024,
        manifest_path,
    )
    return manifest


def incremental_pack(output_path="terrain.dat", max_size_mb=MAX_PACK_SIZE_MB):
    """Keep pack-only tiles and reuse compressed bytes for unchanged tiles."""
    sources = [output_path] if Path(output_path).is_file() else []
    _write_pack(output_path, _GPK_MAGIC, _tile_files("*.qtree"), sources, max_size_mb)


def merge_gpk(file1, file2, output_path, expected_magic=_GPK_MAGIC):
    """Merge packs. First input wins at overlapping coordinates."""
    _write_pack(output_path, expected_magic, {}, [file1, file2])


class GeoPackReader:
    """Random access with bounded cache, including during global scans."""

    def __init__(self, path):
        self.path = Path(path)
        self.f = self.path.open('rb')
        try:
            self._load_header()
        except Exception:
            self.close()
            raise
        self._index = None
        self._tile_cache = OrderedDict()

    def _load_header(self):
        header = self.f.read(_GPK_HEADER_SIZE)
        if len(header) != _HEADER.size:
            raise ValueError(f"Truncated header: {self.path}")
        (self.magic, version, self.grid_w, self.grid_h, self.data_count,
         self.data_size, self.raw_size, self.flags, _) = _HEADER.unpack(header)
        if (self.magic not in (_GPK_MAGIC, _POP_MAGIC) or version != 2
                or (self.grid_w, self.grid_h) != (_GPK_GRID_W, _GPK_GRID_H)
                or self.flags not in (0, 1)
                or os.fstat(self.f.fileno()).st_size != _DATA_START + self.data_size):
            raise ValueError(f"Invalid GeoPack header or size: {self.path}")
        self.use_zstd = bool(self.flags)
        if self.use_zstd:
            try:
                import zstandard as zstd
            except ImportError as exc:
                raise RuntimeError("Reading this GeoPack requires zstandard") from exc
            self._zstd_dctx = zstd.ZstdDecompressor()

    def _read_encoded(self, idx):
        if self._index is None:
            self.f.seek(_GPK_HEADER_SIZE)
            self._index = self.f.read(_GPK_INDEX_SIZE)
        rel_off, size = _ENTRY.unpack_from(self._index, idx * _ENTRY.size)
        if not size:
            return None
        if rel_off + size > self.data_size:
            raise ValueError(f"Tile {idx} outside GeoPack payload")
        self.f.seek(_DATA_START + rel_off)
        blob = self.f.read(size)
        if len(blob) != size:
            raise ValueError(f"Truncated tile {idx}")
        return blob

    def _decode(self, blob):
        return self._zstd_dctx.decompress(blob) if self.use_zstd else blob

    def _read_tile(self, lat, lon):
        idx = _gpk_tile_index(lat, lon)
        if idx in self._tile_cache:
            self._tile_cache.move_to_end(idx)
            return self._tile_cache[idx]
        encoded = self._read_encoded(idx)
        blob = self._decode(encoded) if encoded is not None else None
        self._tile_cache[idx] = blob
        if len(self._tile_cache) > 128:
            self._tile_cache.popitem(last=False)
        return blob

    def query_terrain(self, lat, lon):
        if self.magic != _GPK_MAGIC:
            raise ValueError("Expected a terrain pack")
        lat_int, lon_int = floor(lat), floor(lon)
        blob = self._read_tile(lat_int, lon_int)
        if blob is None:
            return None
        if blob == WATER_BYTE:
            return {'is_leaf': True, 'elevation': 0, 'gradient_level': 0, 'zone': ZONE_WATER}
        payload, codec = unwrap_terrain_tile(blob)
        nav = navigate_qtr6 if codec == 'qtr6' else navigate_qtr5
        return nav(payload, lat - lat_int, lon - lon_int)

    def query_population(self, lat, lon):
        if self.magic != _POP_MAGIC:
            raise ValueError("Expected a population pack")
        lat_int, lon_int = floor(lat), floor(lon)
        blob = self._read_tile(lat_int, lon_int)
        if blob is None:
            return None
        if blob == WATER_BYTE:
            return {'is_leaf': True, 'pop_density': 0, 'urban_zone': 0}
        blob, _ = unwrap_terrain_tile(blob)
        return navigate_qtr5_pop(blob, lat - lat_int, lon - lon_int)

    def close(self):
        if self.f: self.f.close(); self.f = None

    def __enter__(self): return self
    def __exit__(self, *_): self.close()


# ═══════════════════════════════════════════════════════════════════
# 查询 / Query
# ═══════════════════════════════════════════════════════════════════

def _normalize_elevation_result(result):
    if result is None: return None
    result['zone_name'] = ZONE_NAMES.get(result.get('zone', 0), 'Unknown')
    result['gradient_name'] = GRADIENT_NAMES.get(result.get('gradient_level', 0), 'Unknown')
    return result


def _read_payload(directory, lat, lon, suffix):
    try:
        return unwrap_terrain_tile((directory / f"{lon}_{lat}.{suffix}").read_bytes())
    except FileNotFoundError:
        return None, None


class TileReader:
    """A bounded snapshot cache for one plot or raster export."""
    def __init__(self, tile_dir=None, cache_size=256):
        self.directory = Path(TILE_DIR if tile_dir is None else tile_dir)
        self._load = lru_cache(maxsize=cache_size)(_read_payload) if cache_size else _read_payload

    def query_elevation(self, lat, lon):
        la, lo = floor(lat), floor(lon)
        data, codec = self._load(self.directory, la, lo, "qtree")
        if data is None:
            return None
        if data == WATER_BYTE:
            node = {'is_leaf': True, 'elevation': 0, 'gradient_level': 0, 'zone': ZONE_WATER}
        else:
            nav = navigate_qtr6 if codec == 'qtr6' else navigate_qtr5
            node = nav(data, lat - la, lon - lo)
        return _normalize_elevation_result(node)

    def query_population(self, lat, lon):
        la, lo = floor(lat), floor(lon)
        data, _ = self._load(self.directory, la, lo, "pop")
        if data is None:
            return None
        if data == WATER_BYTE:
            node = {'is_leaf': True, 'pop_density': 0, 'urban_zone': 0}
        else:
            node = navigate_qtr5_pop(data, lat - la, lon - lo)
        if node is not None:
            node['urban_name'] = URBAN_NAMES.get(node['urban_zone'], 'Unknown')
        return node


def query_elevation(lat, lon):
    """Read the latest loose tile, including changes since the last call."""
    return TileReader(cache_size=0).query_elevation(lat, lon)


def query_elevation_pack(lat, lon, pack_path="terrain.dat"):
    """从.dat包查询海拔 / Query elevation from .dat pack"""
    with GeoPackReader(pack_path) as reader:
        node = reader.query_terrain(lat, lon)
        return _normalize_elevation_result(node)


def query_population(lat, lon):
    return TileReader(cache_size=0).query_population(lat, lon)


def query_population_pack(lat, lon, pack_path="population.dat"):
    """从.dat包查询人口 / Query population from .dat pack"""
    with GeoPackReader(pack_path) as reader:
        node = reader.query_population(lat, lon)
        if node is None: return None
        node['urban_name'] = URBAN_NAMES.get(node.get('urban_zone', 0), 'Unknown')
        return node
