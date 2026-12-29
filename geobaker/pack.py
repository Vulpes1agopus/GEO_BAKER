"""Experimental GBK1/GBK2 single-file map. Fixed-size directory, independent Zstd frames."""

import heapq
import json
import math
import os
import struct
import tempfile
from collections import Counter, OrderedDict
from dataclasses import dataclass
from pathlib import Path
from zlib import crc32

import numpy as np
import rasterio
import zstandard as zstd
from rasterio.warp import transform

from .block_codec import BLOCK, MAX_RAW, MODES, best_block, decode
from .grid import LAYERS, Grid, MetricGrid, reference_grid, validate
from .sources import read_reference, save_reference

# Directory order is block row, block column, then layer. Prefix sums give offsets.
HEADER = struct.Struct(
    "<4sIII"
)  # magic, JSON bytes, entry count, metadata + directory CRC
ENTRY = struct.Struct("<cIdI")  # transform, frame length, height step, frame CRC
MAX_META = 1024 * 1024


def _blocks(grid):
    for row in range(0, grid.height, BLOCK):
        for col in range(0, grid.width, BLOCK):
            yield (
                slice(row, min(row + BLOCK, grid.height)),
                slice(col, min(col + BLOCK, grid.width)),
            )


@dataclass(frozen=True)
class Candidate:
    mode: str
    step: float
    offset: int
    size: int
    sse: float
    peak: float


def _frontier(options):
    """Lower convex envelope of measured (bytes, squared error) pairs."""
    hull = []
    for c in sorted(options, key=lambda v: (v.size, v.sse)):
        if hull and c.sse >= hull[-1].sse:
            continue
        while len(hull) >= 2:
            a, b = hull[-2:]
            if (a.sse - b.sse) * (c.size - b.size) > (b.sse - c.sse) * (
                b.size - a.size
            ):
                break
            hull.pop()
        hull.append(c)
    return hull


def _allocate(options, overhead, target):
    """Spend remaining bytes on high marginal SSE reductions. Discrete heuristic."""
    chosen = [row[0] for row in options]
    minimum = overhead + sum(c.size for c in chosen)
    if target is None:
        return chosen
    if minimum > target:
        raise ValueError(
            f"Budget {target} B is too small. Smallest tested package: {minimum} B."
        )
    room = target - minimum
    queue = []

    def offer(i, j):
        if j < len(options[i]):
            a, b = options[i][j - 1 : j + 1]
            gain = (a.sse - b.sse) / (b.size - a.size)
            heapq.heappush(queue, (-gain, i, j))

    for i in range(len(options)):
        offer(i, 1)
    while queue:
        _, i, j = heapq.heappop(queue)
        c = options[i][j]
        cost = c.size - chosen[i].size
        if cost <= room:
            chosen[i] = c
            room -= cost
            offer(i, j + 1)
    return chosen


def _choices(layers, window, band, error, budget, strategy, encoder, spool):
    a = layers[band][window]
    cover = layers[1][window]
    steps = [0.0]
    if band == 0 and error:
        # Float32 reconstruction can round outward. Always verify actual error.
        steps.extend(error * 2.0 / (2**k) for k in range(5 if budget else 1))
    shortcut = strategy == "fast" and not budget and len(steps) > 1
    if shortcut:
        steps.reverse()
    options = []
    for step in steps:
        result = best_block(a, band, strategy, step, cover, encoder)
        if result is None:
            continue
        mode, payload = result
        out = decode(payload, a.shape, mode, step, cover)
        sse = peak = 0.0
        if step:
            valid = np.isfinite(a)
            if not np.array_equal(np.isfinite(out), valid):
                continue
            diff = out[valid].astype("float64") - a[valid]
            peak = float(np.abs(diff).max(initial=0))
            if peak > error:
                continue
            sse = float(np.sum(diff * diff))
        elif not np.array_equal(a, out, equal_nan=True):
            raise ValueError(f"Lossless transform {mode} failed round-trip")
        options.append(Candidate(mode, step, spool.tell(), len(payload), sse, peak))
        spool.write(payload)
        if shortcut:
            break
    return _frontier(options)


def _publish(path, write):
    path = Path(path)
    if path.exists():
        raise FileExistsError(f"Output exists: {path}")
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=path.parent, prefix=".gbk-") as tmp:
        stage = Path(tmp) / path.name
        write(stage)
        # Atomic no-clobber publication, including concurrent writers.
        if os.name == "nt":
            stage.rename(path)  # Windows rename refuses an existing destination
        else:
            os.link(stage, path)


def write_pack(
    grid,
    layers,
    sources,
    output,
    *,
    max_error=0.0,
    target_bytes=None,
    strategy="adaptive",
    level=6,
    target_ratio=None,
):
    projected = isinstance(grid, MetricGrid)
    magic = b"GBK2" if projected else b"GBK1"
    if target_ratio is not None:
        if (
            target_bytes is not None
            or not math.isfinite(target_ratio)
            or target_ratio < 1
        ):
            raise ValueError("Use either target_bytes or a finite target_ratio >= 1")
        target_bytes = int(grid.width * grid.height * 12 / target_ratio)
    if not math.isfinite(max_error) or not 0 <= max_error <= 1e6:
        raise ValueError(
            "Height error must be finite and between 0 and 1,000,000 metres"
        )
    if target_bytes is not None and (
        not isinstance(target_bytes, int) or target_bytes <= 0
    ):
        raise ValueError("target_bytes must be a positive integer")
    if strategy not in ("fixed", "fast", "adaptive", "joint") or not 1 <= level <= 19:
        raise ValueError("Expected fixed/fast/adaptive/joint and Zstd level 1–19")
    if Path(output).exists():
        raise FileExistsError(f"Output exists: {output}")
    validate(layers, grid)
    meta = json.dumps(
        {
            **(
                {
                    "width": grid.width,
                    "height": grid.height,
                    "west": grid.west,
                    "north": grid.north,
                    "pixel": grid.pixel,
                    "crs": grid.crs,
                }
                if projected
                else {"size": grid.size, "bbox": grid.bounds}
            ),
            "sources": sources,
            "max_error_m": int(max_error)
            if float(max_error).is_integer()
            else max_error,
        },
        separators=(",", ":"),
        allow_nan=False,
    ).encode()
    if len(meta) > MAX_META:
        raise ValueError("Source metadata too large")
    encoder = zstd.ZstdCompressor(level=level)
    with tempfile.TemporaryFile() as spool:
        options = [
            _choices(
                layers, window, band, max_error, target_bytes, strategy, encoder, spool
            )
            for window in _blocks(grid)
            for band in range(3)
        ]
        overhead = HEADER.size + len(meta) + len(options) * ENTRY.size
        chosen = _allocate(options, overhead, target_bytes)
        expected = overhead + sum(c.size for c in chosen)

        def write(path):
            entries = bytearray()
            with path.open("wb") as dst:
                dst.seek(overhead)
                for c in chosen:
                    spool.seek(c.offset)
                    data = spool.read(c.size)
                    entries.extend(
                        ENTRY.pack(c.mode.encode(), c.size, c.step, crc32(data))
                    )
                    dst.write(data)
                if dst.tell() != expected or (
                    target_bytes is not None and expected > target_bytes
                ):
                    raise ValueError("Package length disagrees with allocation")
                dst.seek(0)
                dst.write(
                    HEADER.pack(magic, len(meta), len(chosen), crc32(meta + entries))
                )
                dst.write(meta)
                dst.write(entries)

        _publish(output, write)
    return {
        "bytes": expected,
        "directory_and_header": overhead,
        "transforms": dict(Counter(c.mode for c in chosen)),
        "height_steps": dict(Counter(c.step for c in chosen[::3])),
        "max_error_m": max(c.peak for c in chosen),
        "rmse_m": math.sqrt(sum(c.sse for c in chosen) / np.isfinite(layers[0]).sum()),
    }


def pack(reference, output, **options):
    """Pack an existing GeoBaker reference without resampling or accessing the network."""
    ref = Path(reference)
    if ref.is_dir():
        ref = ref / "reference.tif"
    if not ref.is_file():
        raise ValueError("Expected a local reference.tif or map directory")
    with rasterio.open(ref, driver="GTiff") as ds:
        grid = reference_grid(ds)
    layers, sources = read_reference(ref, grid)
    return write_pack(grid, layers, sources, output, **options)


class MapReader:
    """One read-only handle per thread. Coordinates are longitude, latitude."""

    def __init__(self, path, cache_blocks=24):
        if not isinstance(cache_blocks, int) or cache_blocks < 0:
            raise ValueError("Cache size must be a nonnegative integer")
        self._cache = OrderedDict()
        self._limit = cache_blocks
        self._file = Path(path).open("rb")  # noqa: SIM115 - owned by this context manager
        try:
            self._open()
        except Exception:
            self.close()
            raise

    def _open(self):
        raw = self._file.read(HEADER.size)
        if len(raw) != HEADER.size:
            raise ValueError("Truncated GBK header")
        magic, n, count, checksum = HEADER.unpack(raw)
        if (
            magic not in (b"GBK1", b"GBK2")
            or n > MAX_META
            or count > 3 * math.ceil(4096 / BLOCK) ** 2
        ):
            raise ValueError("Invalid GBK header")
        meta = self._file.read(n)
        table = self._file.read(count * ENTRY.size)
        if len(table) != count * ENTRY.size or crc32(meta + table) != checksum:
            raise ValueError("Corrupt map directory")
        try:
            info = json.loads(meta)
            self.version = magic.decode("ascii")
            if magic == b"GBK1":
                self.grid = Grid(tuple(info["bbox"]), info["size"])
            else:
                self.grid = MetricGrid(
                    info["crs"],
                    info["west"],
                    info["north"],
                    info["pixel"],
                    info["width"],
                    info["height"],
                )
            self.sources = info["sources"]
            if not isinstance(self.sources, list):
                raise TypeError("Invalid source list")
            self.error = float(info["max_error_m"])
            if not 0 <= self.error <= 1e6:
                raise ValueError("Invalid error bound")
        except (TypeError, KeyError, OverflowError) as exc:
            raise ValueError("Bad map metadata") from exc
        self._columns = math.ceil(self.grid.width / BLOCK)
        if count != 3 * self._columns * math.ceil(self.grid.height / BLOCK):
            raise ValueError("Incorrect block count")
        offset = self._file.tell()
        self._entries = []
        for i, (tag, length, step, checksum) in enumerate(ENTRY.iter_unpack(table)):
            mode = tag.decode("ascii")
            if (
                mode not in MODES[i % 3]
                or not 0 < length <= MAX_RAW + 1024
                or not 0 <= step <= 2 * self.error
                or (i % 3 and step)
            ):
                raise ValueError("Invalid block directory entry")
            self._entries.append((offset, length, mode, step, checksum))
            offset += length
        if os.fstat(self._file.fileno()).st_size != offset:
            raise ValueError("Incorrect package size")

    def close(self):
        self._cache.clear()
        self._file.close()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    def _read(self, row, col, band):
        index = (row * self._columns + col) * 3 + band
        if index in self._cache:
            self._cache.move_to_end(index)
            return self._cache[index]
        offset, length, mode, step, checksum = self._entries[index]
        self._file.seek(offset)
        payload = self._file.read(length)
        if len(payload) != length or crc32(payload) != checksum:
            raise ValueError(f"Corrupt block {index}")
        cover = self._read(row, col, 1) if mode == "J" else None
        shape = (
            min(BLOCK, self.grid.height - row * BLOCK),
            min(BLOCK, self.grid.width - col * BLOCK),
        )
        array = decode(payload, shape, mode, step, cover)
        if self._limit:
            self._cache[index] = array
            if len(self._cache) > self._limit:
                self._cache.popitem(last=False)
        return array

    def sample(self, lon, lat, layers=LAYERS):
        if not (-180 <= lon <= 180 and -90 <= lat <= 90):
            raise ValueError("Point outside map")
        w, s, e, n = self.grid.bounds
        if not w <= lon <= e or not s <= lat <= n:
            raise ValueError("Point outside map")
        if isinstance(self.grid, MetricGrid):
            w, s, e, n = self.grid.extent
            xs, ys = transform("EPSG:4326", self.grid.crs, [lon], [lat])
            lon, lat = xs[0], ys[0]
            # Snap sub-micrometre projection roundoff at exact pixel boundaries.
            u, v = (lon - w) / self.grid.pixel, (n - lat) / self.grid.pixel
            if abs(u - round(u)) < 1e-8:
                u = round(u)
            if abs(v - round(v)) < 1e-8:
                v = round(v)
        else:
            if lon == e or lat == s:
                raise ValueError("Point outside map (west and north edges included)")
            u, v = (
                min(self.grid.width - 1, int((lon - w) * self.grid.width / (e - w))),
                min(self.grid.height - 1, int((n - lat) * self.grid.height / (n - s))),
            )
        if not (0 <= u < self.grid.width and 0 <= v < self.grid.height):
            raise ValueError("Point outside map (west and north edges included)")
        x, y = int(u), int(v)
        values = {}
        for key in layers:
            block = self._read(y // BLOCK, x // BLOCK, LAYERS.index(key))
            value = float(block[y % BLOCK, x % BLOCK])
            values[key] = value if math.isfinite(value) else None
        return values

    def window(self, row, col, height, width, layers=LAYERS):
        if not (
            0 <= row < row + height <= self.grid.height
            and 0 <= col < col + width <= self.grid.width
        ):
            raise ValueError("Requested window outside map")
        indices = [LAYERS.index(k) for k in layers]
        result = np.empty((len(indices), height, width), dtype="float32")
        for y in range(row // BLOCK, (row + height - 1) // BLOCK + 1):
            for x in range(col // BLOCK, (col + width - 1) // BLOCK + 1):
                y0, x0 = y * BLOCK, x * BLOCK
                a, b = max(y0, row), max(x0, col)
                h, w = min(y0 + BLOCK, row + height), min(x0 + BLOCK, col + width)
                for i, band in enumerate(indices):
                    tile = self._read(y, x, band)
                    result[i, a - row : h - row, b - col : w - col] = tile[
                        a - y0 : h - y0, b - x0 : w - x0
                    ]
        return result

    def read(self):
        data = self.window(0, 0, self.grid.height, self.grid.width)
        validate(data, self.grid)
        return data

    def decoded_sources(self):
        """Retain the declared prior error when exporting or transcoding."""
        sources = list(self.sources)
        if self.error:
            sources.append(
                {
                    "operation": self.version + " decode",
                    "max_height_error_m": self.error,
                }
            )
        return sources

    def unpack(self, path):
        """Export the decoded reference. A lossy pack stays lossy."""
        data = self.read()
        _publish(
            path,
            lambda dst: save_reference(dst, self.grid, data, self.decoded_sources()),
        )
