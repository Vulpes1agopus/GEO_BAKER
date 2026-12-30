import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import numpy as np
import zstandard as zstd

from geobaker import MapReader, pack
from geobaker.__main__ import demo, main
from geobaker.block_codec import _CLASSES, _bitplanes, _variants, decode
from geobaker.grid import LAYERS
from geobaker.pack import write_pack
from geobaker.sources import read_reference, save_reference


class CodecTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.path = self.root / "result.gbk"
        self.grid, self.layers, self.sources = demo(139)
        self.layers[0, 0, :] = np.nan
        self.layers[0, 10, 10] = -28
        self.layers[1, :2, :2] = np.nan
        self.layers[2, 2, :] = 0

    def encode(self, **options):
        return write_pack(self.grid, self.layers, self.sources, self.path, **options)

    def test_reversible_transforms(self):
        rng = np.random.default_rng(123)
        modes = set()
        for shape in ((1, 1), (1, 128), (33, 63), (128, 128)):
            words = rng.integers(0, 2**32, size=shape, dtype="uint32")
            words[1::2] = words[::2][: shape[0] // 2]
            cover = rng.choice([10, 50, 80, np.nan], size=shape)
            for tag, raw in _variants(words, 2, "joint", cover):
                modes.add(tag)
                restored = decode(zstd.compress(raw), shape, tag, 0, cover)
                np.testing.assert_array_equal(words, restored.view("<u4"))
            ids = rng.integers(0, len(_CLASSES), size=shape, dtype="uint8")
            actual = decode(zstd.compress(_bitplanes(ids, 4)), shape, "K", 0)
            expected = _CLASSES[ids].astype("float32")
            expected[expected == 0] = np.nan
            np.testing.assert_equal(actual, expected)
            levels = rng.integers(-100, 100, size=shape, dtype="<i4")
            for tag, raw in _variants(levels.view("<u4"), 0, "joint", cover, True):
                modes.add(tag)
                decoded = decode(zstd.compress(raw), shape, tag, 0.5, cover)
                np.testing.assert_equal(decoded, levels * 0.5)
        self.assertEqual(modes, set("FXHLPSJB"))

    def test_lossless_lazy_read_and_cross_block_window(self):
        report = self.encode()
        self.assertEqual(report["bytes"], self.path.stat().st_size)
        with MapReader(self.path, cache_blocks=1) as reader:
            self.assertFalse(reader._cache)
            self.assertEqual(
                reader.sample(7, 46.3, ["elevation_m"]), {"elevation_m": None}
            )
            self.assertEqual(len(reader._cache), 1)
            np.testing.assert_equal(
                reader.window(125, 125, 14, 14), self.layers[:, 125:, 125:]
            )
            np.testing.assert_equal(reader.read(), self.layers)
            self.assertEqual(reader.sources, self.sources)
            self.assertEqual(len(reader._cache), 1)
            with self.assertRaises(ValueError):
                reader.sample(7.4, 46)
            with self.assertRaises(ValueError):
                reader.window(-1, 0, 1, 1)
            with self.assertRaises(ValueError):
                reader.window(0, 0, 140, 139)
            with self.assertRaises(ValueError):
                reader.sample(7, 46.1, ["fake_layer"])

    def test_sample_at_crossing_of_four_blocks(self):
        self.grid, self.layers, self.sources = demo(192)
        # A one-pixel river down the first column of the eastern blocks.
        self.layers[1, :, 127:130] = [30, 80, 30]
        self.layers[0, 127:130, :] = [[12], [22], [32]]
        self.encode(strategy="joint")
        with MapReader(self.path, cache_blocks=1) as reader:
            np.testing.assert_equal(
                reader.window(127, 127, 3, 3), self.layers[:, 127:130, 127:130]
            )
            for x, y, height, cover in (
                (128, 128, 22, 80),
                (127.99, 128, 22, 30),
                (128, 127.99, 12, 80),
                (128.01, 128.01, 22, 80),
            ):
                lon, lat = self.grid.transform * (x, y)
                sample = reader.sample(lon, lat)
                self.assertEqual(sample["elevation_m"], height)
                self.assertEqual(sample["worldcover"], cover)

    def test_height_budget_and_precision(self):
        high = self.encode(max_error=1, strategy="joint")
        self.path = self.root / "exact.gbk"
        exact = self.encode(max_error=0, strategy="joint")
        budget = (exact["bytes"] + high["bytes"]) // 2
        self.path = self.root / "budget.gbk"
        result = self.encode(max_error=1, target_bytes=budget, strategy="joint")
        self.assertLessEqual(self.path.stat().st_size, budget)
        self.assertLessEqual(result["rmse_m"], high["rmse_m"])
        self.assertGreater(len(result["height_steps"]), 1)
        with MapReader(self.path, cache_blocks=0) as reader:
            data = reader.read()
            self.assertFalse(reader._cache)
            np.testing.assert_equal(data[1:], self.layers[1:])
            np.testing.assert_equal(np.isnan(data), np.isnan(self.layers))
            diff = data[0].astype("float64") - self.layers[0]
            self.assertLessEqual(float(np.nanmax(np.abs(diff))), 1.0)
            self.assertAlmostEqual(
                float(np.sqrt(np.nanmean(diff**2))), result["rmse_m"], places=10
            )

    def test_impossible_budget_leaves_no_file_or_overwrite(self):
        with self.assertRaisesRegex(ValueError, "Smallest tested"):
            self.encode(target_bytes=100)
        self.assertFalse(self.path.exists())
        self.path.write_bytes(b"prior")
        with self.assertRaises(FileExistsError):
            self.encode()
        self.assertEqual(self.path.read_bytes(), b"prior")

    def test_damaged_directory_truncation_and_frame(self):
        self.encode()
        good = self.path.read_bytes()
        for blob in (
            good[:4],
            good[:-1],
            good + b"extra",
            good[:23] + bytes([good[23] ^ 1]) + good[24:],
        ):
            self.path.write_bytes(blob)
            with self.assertRaises(ValueError):
                MapReader(self.path)
        self.path.write_bytes(good[:-1] + bytes([good[-1] ^ 1]))
        with MapReader(self.path) as reader:
            reader.sample(7.0, 46.3)
            with self.assertRaisesRegex(ValueError, "Corrupt block"):
                reader.read()

    def test_pack_unpack_and_offline_cli(self):
        ref = self.root / "reference.tif"
        save_reference(ref, self.grid, self.layers, self.sources)
        pack(self.root, self.path)
        other = self.root / "copy.gbk"
        tif = self.root / "copy.tif"
        with (
            contextlib.redirect_stdout(io.StringIO()),
            patch("geobaker.sources.download", side_effect=AssertionError),
        ):
            main(
                [
                    "build",
                    "--bbox",
                    "7",
                    "46",
                    "7.4",
                    "46.3",
                    "--resolution",
                    "139",
                    "--offline",
                    "--reference",
                    str(ref),
                    "--format",
                    "pack",
                    "-o",
                    str(other),
                ]
            )
            self.assertEqual(self.path.read_bytes(), other.read_bytes())
            main(["unpack", str(other), "-o", str(tif)])
            main(["verify", str(other)])
            with contextlib.redirect_stdout(io.StringIO()) as log:
                main(["sample", str(other), "7", "46.3"])
                self.assertEqual(json.loads(log.getvalue()), dict.fromkeys(LAYERS))
            main(
                [
                    "pack",
                    str(tif),
                    "--strategy",
                    "fixed",
                    "--max-error",
                    "0.5",
                    "-o",
                    str(self.root / "fixed.gbk"),
                ]
            )
        np.testing.assert_equal(read_reference(tif, self.grid)[0], self.layers)

    def test_empty_blocks_and_bounded_odd_grid(self):
        self.layers[0, :128, :128] = np.nan
        self.layers[2, 128:, 128:] = np.nan
        self.encode(max_error=0.1)
        with MapReader(self.path) as reader:
            values = reader.read()
            self.assertLessEqual(
                np.nanmax(np.abs(values[0].astype("float64") - self.layers[0])), 0.1
            )
            np.testing.assert_equal(np.isnan(values), np.isnan(self.layers))
            np.testing.assert_equal(values[1:], self.layers[1:])

    def test_validation(self):
        for options in (
            {"max_error": float("nan")},
            {"max_error": -1},
            {"level": 25},
            {"target_bytes": 0},
            {"strategy": "unknown"},
        ):
            with self.assertRaises(ValueError):
                self.encode(**options)
        for blob in (b"broken", zstd.compress(bytes(90000))):
            with self.assertRaises(ValueError):
                decode(blob, (1, 1), "F", 0)

    def test_fast_ratio_and_assets_from_pack(self):
        from geobaker import compile_map

        report = self.encode(max_error=1, target_ratio=2, strategy="fast")
        self.assertLessEqual(report["bytes"], self.layers.nbytes // 2)
        out = self.root / "assets"
        compile_map(
            bbox=self.grid.bounds,
            resolution=self.grid.size,
            output=out,
            reference=self.path,
            offline=True,
        )
        data, sources = read_reference(out / "reference.tif", self.grid)
        self.assertEqual(sources[-1]["max_height_error_m"], 1)
        with MapReader(self.path) as reader:
            np.testing.assert_equal(data, reader.read())
        with self.assertRaises(ValueError):
            compile_map(
                bbox=self.grid.bounds,
                resolution=128,
                output=self.root / "wrong",
                reference=self.path,
            )
        with self.assertRaises(ValueError):
            write_pack(
                self.grid,
                self.layers,
                self.sources,
                self.root / "x",
                target_bytes=50000,
                target_ratio=2,
            )

    def test_fast_quantized_odd_shape_and_huge_fallback(self):
        self.layers[0, 5, 5] = 1e12
        self.encode(max_error=0.5, strategy="fast")
        with MapReader(self.path) as reader:
            data = reader.read()
        self.assertLessEqual(np.nanmax(np.abs(data[0] - self.layers[0])), 0.5)
        np.testing.assert_equal(data[1:], self.layers[1:])
