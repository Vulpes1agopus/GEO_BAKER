"""Reversible block transforms and optional error-bounded height quantization."""

import math

import numpy as np
import zstandard as zstd

# Each block carries its own predictor. X/H/L/P operate on 32-bit words
# modulo 2**32, so they are also reversible for arbitrary float bit patterns.
MODES = {0: "FXHLPJB", 1: "CK", 2: "FXHLPSJ"}
BLOCK = 128
MAX_RAW = BLOCK * BLOCK * 4 + 2 * BLOCK


def _shuffle(words):
    return (
        np.ascontiguousarray(words, dtype="<u4").view("u1").reshape(-1, 4).T.tobytes()
    )


def _unshuffle(data, shape):
    if len(data) != 4 * math.prod(shape):
        raise ValueError("Wrong word count")
    return np.frombuffer(data, "u1").reshape(4, -1).T.copy().view("<u4").reshape(shape)


def _zigzag(values):
    signed = values.view("<i4")
    return ((signed << 1) ^ (signed >> 31)).view("<u4")


def _unzigzag(values):
    return (values >> 1) ^ (np.uint32(0) - (values & 1))


def _pyramid(a, inverse=False):
    """Use the top left cell of each 2x2 group as its parent, recursively."""
    result = a.copy()
    strides = [1 << k for k in range((max(a.shape) - 1).bit_length())]
    for stride in reversed(strides) if inverse else strides:
        plane = result[::stride, ::stride]
        parent = plane[::2, ::2].copy()
        for y, x in ((0, 1), (1, 0), (1, 1)):
            child = plane[y::2, x::2]
            base = parent[: child.shape[0], : child.shape[1]]
            if inverse:
                child += base
            else:
                child -= base
    return result


def _runs(words):
    # Exact separable runs capture repeated source cells after upsampling.
    rows = np.r_[True, np.any(words[1:] != words[:-1], axis=1)]
    cols = np.r_[True, np.any(words[:, 1:] != words[:, :-1], axis=0)]
    if rows.all() and cols.all():
        return None
    flags = np.packbits(np.r_[rows, cols]).tobytes()
    return flags + _shuffle(words[rows][:, cols])


def _expand(data, shape):
    h, w = shape
    start = (h + w + 7) // 8
    bits = np.unpackbits(np.frombuffer(data[:start], "u1"))
    if len(bits) < h + w or not bits[0] or not bits[h]:
        raise ValueError("Bad population runs")
    rows, cols = bits[:h].cumsum(dtype=int) - 1, bits[h : h + w].cumsum(dtype=int) - 1
    values = _unshuffle(data[start:], (int(rows[-1] + 1), int(cols[-1] + 1)))
    return values[rows[:, None], cols]


def _order(cover):
    # Stable class grouping, with an explicit group for unknown land cover.
    return np.argsort(np.nan_to_num(cover).astype("u1").ravel(), kind="stable")


def _difference(a, axis):
    out = a.copy()
    if axis == 1:
        out[:, 1:] -= a[:, :-1]
    else:
        out[1:] -= a[:-1]
    return out


# Freeze class assignments in the on-disk format even if the GIS legend changes.
_CLASSES = np.array([0, 10, 20, 30, 40, 50, 60, 70, 80, 90, 95, 100], dtype="u1")


def _bitplanes(values, width):
    shifts = np.arange(width, dtype="uint32")[:, None]
    bits = (values.reshape(1, -1) >> shifts) & 1
    return np.packbits(bits.astype("u1"), axis=1).tobytes()


def _unpack_planes(data, shape, width):
    count = math.prod(shape)
    if not 1 <= width <= 32 or len(data) != width * ((count + 7) // 8):
        raise ValueError("Incorrect bit plane size")
    packed = np.frombuffer(data, dtype="u1").reshape(width, -1)
    bits = np.unpackbits(packed, axis=1, count=count).astype("uint32")
    values = np.bitwise_or.reduce(
        bits << np.arange(width, dtype="uint32")[:, None], axis=0
    )
    return values.reshape(shape)


def _variants(words, band, strategy, cover, quantized=False):
    if strategy == "fast" and band == 2:
        runs = _runs(words)
        if runs is not None:
            yield "S", runs
        else:
            yield "F", words.tobytes()
        return
    if strategy not in ("fixed", "fast"):
        yield "F", words.tobytes()
        xor = words.copy()
        xor[:, 1:] ^= words[:, :-1]
        yield "X", _shuffle(xor)
    horizontal = _difference(words, 1)
    if strategy != "fast" or quantized:
        residual = _zigzag(horizontal)
    if strategy != "fast":
        yield "H", _shuffle(residual)
    if strategy == "fixed":
        return
    if quantized:
        width = max(1, int(residual.max()).bit_length())
        if width <= 16:
            yield "B", bytes([width]) + _bitplanes(residual, width)
    yield "L", _shuffle(_zigzag(_difference(horizontal, 0)))
    if strategy == "fast":
        return
    yield "P", _shuffle(_zigzag(_pyramid(words)))
    if band == 2:
        runs = _runs(words)
        if runs is not None:
            yield "S", runs
    if strategy == "joint":
        grouped = words.ravel()[_order(cover)].reshape(1, -1)
        yield "J", _shuffle(_zigzag(_difference(grouped, 1)))


def best_block(a, band, strategy, step, cover, compressor):
    """Return smallest actual compressed payload for this quantization."""
    if band == 1:
        cover_bytes = np.nan_to_num(a).astype("u1")
        plain = compressor.compress(cover_bytes.tobytes())
        if strategy not in ("fixed", "fast"):
            ids = np.searchsorted(_CLASSES, cover_bytes)
            packed = compressor.compress(_bitplanes(ids.astype("u1"), 4))
            if len(packed) < len(plain):
                return "K", packed
        return "C", plain
    if step:
        valid = np.isfinite(a)
        levels = np.rint(a[valid].astype("float64") / step)
        if np.any(np.abs(levels) > 2147483647):
            return None
        values = np.full(a.shape, -2147483648, dtype="<i4")
        values[valid] = levels
        words = values.view("<u4")
    else:
        words = np.ascontiguousarray(a, dtype="<f4").view("<u4")
    candidates = (
        (mode, compressor.compress(data))
        for mode, data in _variants(words, band, strategy, cover, bool(step))
    )
    return min(candidates, key=lambda p: len(p[1]))


def decode(payload, shape, mode, step, cover=None):
    try:
        size = zstd.frame_content_size(payload)
        if not 0 < size <= MAX_RAW:
            raise ValueError("Invalid decompressed block length")
        data = zstd.ZstdDecompressor(max_window_size=1024).decompress(
            payload, max_output_size=MAX_RAW, allow_extra_data=False
        )
    except zstd.ZstdError as exc:
        raise ValueError("Invalid Zstd block") from exc
    if mode in ("C", "K"):
        if mode == "K":
            ids = _unpack_planes(data, shape, 4)
            if np.any(ids >= len(_CLASSES)):
                raise ValueError("Invalid WorldCover index")
            out = _CLASSES[ids].astype("float32")
        else:
            out = np.frombuffer(data, "u1").astype("float32").reshape(shape)
        out[out == 0] = np.nan
        return out
    if mode == "F":
        words = np.frombuffer(data, "<u4").reshape(shape)
    elif mode == "B":
        words = _unzigzag(_unpack_planes(data[1:], shape, data[0]))
        words.cumsum(axis=1, dtype="<u4", out=words)
    elif mode == "S":
        words = _expand(data, shape)
    else:
        words = _unshuffle(data, shape)
        if mode == "X":
            np.bitwise_xor.accumulate(words, axis=1, out=words)
        else:
            words = _unzigzag(words)
            if mode == "P":
                words = _pyramid(words, True)
            elif mode == "J":
                if cover is None:
                    raise ValueError("Missing predictor layer")
                restored = np.empty(words.size, dtype="<u4")
                restored[_order(cover)] = words.cumsum(dtype="<u4")
                words = restored.reshape(shape)
            elif mode in ("H", "L"):
                if mode == "L":
                    words.cumsum(axis=0, dtype="<u4", out=words)
                words.cumsum(axis=1, dtype="<u4", out=words)
            else:
                raise ValueError("Unknown transform")
    if step:
        values = words.view("<i4")
        out = values.astype("float64") * step
        out[values == -2147483648] = np.nan
        return out.astype("float32")
    return words.view("<f4")
