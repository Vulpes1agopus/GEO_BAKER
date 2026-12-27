import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import numpy as np
import rasterio
from PIL import Image
from rasterio.transform import from_bounds
from rasterio.warp import transform_bounds

from geobaker import sources
from geobaker.__main__ import demo, main
from geobaker.assets import build, slopes
from geobaker.grid import Grid, validate


class CompilerTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.out = self.root / "map"
        self.grid = Grid((0.0, 0.0, 1.0, 1.0), 4)
        self.bands = np.empty((3, 4, 4), dtype="float32")
        self.bands[0] = 25
        self.bands[1] = 50
        self.bands[2] = 120
        self.bands[:, 0, 0] = (-28, 10, 0)
        self.bands[:, 0, 1] = (455, 80, 20)
        self.bands[:, 0, 2] = (0, 40, np.nan)
        self.bands[:, 0, 3] = (np.nan, np.nan, 35)

    def write(self, name, data, crs="EPSG:4326", bounds=None, nodata=np.nan):
        path = self.root / name
        extent = transform_bounds("EPSG:4326", crs, *(bounds or self.grid.bounds))
        with rasterio.open(
            path,
            "w",
            driver="GTiff",
            count=1,
            dtype=data.dtype,
            height=data.shape[0],
            width=data.shape[1],
            crs=crs,
            transform=from_bounds(*extent, data.shape[1], data.shape[0]),
            nodata=nodata,
        ) as ds:
            ds.write(data, 1)
        return path

    def load(self, key):
        with Image.open(self.out / (key + ".png")) as im:
            return np.asarray(im)

    def test_published_assets_and_reference(self):
        before = self.bands.copy()
        report = build(self.grid, self.bands, [], self.out)
        np.testing.assert_equal(before, self.bands)
        ref, _ = sources.read_reference(self.out / "reference.tif", self.grid)
        np.testing.assert_equal(before, ref)
        self.assertEqual(self.load("water")[0].tolist(), [0, 255, 0, 0])
        self.assertEqual(self.load("urban")[0].tolist(), [0, 0, 0, 0])
        self.assertEqual(self.load("validity")[0].tolist(), [7, 7, 3, 4])
        self.assertEqual(self.load("heightmap")[0, :2].tolist(), [0, 65535])
        self.assertEqual(self.load("population")[0].tolist(), [0, 0, 0, 0])
        self.assertEqual(report["positive_density_on_water_before"], 1)
        p = report["aligned_population_estimate"]
        self.assertAlmostEqual(
            p["known"], p["game_land"] + p["unknown_cover"] + p["on_water"]
        )
        meta = json.loads((self.out / "metadata.json").read_text(encoding="utf-8"))
        self.assertEqual(meta["textures"]["heightmap"]["min"], -28)
        self.assertEqual(meta["textures"]["heightmap"]["max"], 455)
        self.assertNotIn(
            "__PAYLOAD__", (self.out / "index.html").read_text(encoding="utf-8")
        )
        files = json.loads((self.out / "sha256.json").read_text(encoding="utf-8"))
        self.assertEqual(len(files), 12)
        for file, sha in files.items():
            self.assertEqual(sources.digest(self.out / file), sha)

    def test_local_projection_zero_nodata_and_resampling(self):
        a = self.write("dem.tif", self.bands[0], crs="EPSG:3857")
        b = self.write(
            "esa.tif", np.array([[10, 80], [50, 0]], dtype="uint8"), nodata=0
        )
        c = self.write("pop.tif", np.tile(np.array([20, 0], dtype="float32"), (8, 4)))
        with patch("geobaker.sources.download", side_effect=AssertionError):
            main(
                [
                    "build",
                    "--offline",
                    "--bbox",
                    "0",
                    "0",
                    "1",
                    "1",
                    "--resolution",
                    "4",
                    "--dem",
                    str(a),
                    "--population",
                    str(c),
                    "--landcover",
                    str(b),
                    "-o",
                    str(self.out),
                ]
            )
        data, _ = sources.read_reference(self.out / "reference.tif", self.grid)
        self.assertTrue(np.isnan(data[0, 0, -1]))
        self.assertAlmostEqual(float(data[0, 0, 0]), -28, delta=0.2)
        self.assertTrue(np.isnan(data[1, -1, -1]))
        self.assertEqual(data[1, 0].tolist(), [10, 10, 80, 80])
        np.testing.assert_allclose(data[2], 10)

    def test_local_clip_preserves_coverage(self):
        a = self.write(
            "dem.tif",
            np.zeros((2, 2), dtype="float32"),
            bounds=(0, 0, 0.5, 0.5),
            nodata=None,
        )
        with rasterio.open(a) as ds:
            data = sources.align(ds, self.grid, 0)
        self.assertEqual(int(np.isnan(data).sum()), 12)
        self.assertEqual(data[-1, 0], 0)

    def test_mosaic_two_adjacent_remote_blocks(self):
        mosaic = np.full((4, 4), np.nan, dtype="float32")
        for i in range(2):
            path = self.write(
                str(i) + ".tif",
                np.full((4, 2), i * 10 + 10, dtype="uint8"),
                bounds=(i / 2, 0, (i + 1) / 2, 1),
                nodata=0,
            )
            with rasterio.open(path) as ds:
                arr = sources.read_cog(ds, self.grid, 1)
                np.copyto(mosaic, arr, where=np.isfinite(arr))
        np.testing.assert_equal(mosaic, np.tile([10, 10, 20, 20], (4, 1)))

    def test_slope_uses_pixel_spacing_and_no_cross_water_differences(self):
        z = np.tile(np.arange(6, dtype="float32"), (6, 1))
        mask = np.ones_like(z, dtype=bool)
        mask[2, 2] = False
        a = slopes(z, mask, np.ones((6, 1)), 1.0)
        self.assertAlmostEqual(a[3, 4], 45.0)
        self.assertTrue(np.isnan(a[0]).all())
        self.assertTrue(np.isnan(a[2, 1:4]).all())

    def test_reference_rebuild_identical_pngs(self):
        with patch("geobaker.sources.download", side_effect=AssertionError):
            main(["demo", "--resolution", "64", "-o", str(self.out)])
            next_map = self.root / "copy"
            main(
                [
                    "build",
                    "--offline",
                    "--bbox",
                    "7",
                    "46",
                    "7.4",
                    "46.3",
                    "--resolution",
                    "64",
                    "--reference",
                    str(self.out / "reference.tif"),
                    "-o",
                    str(next_map),
                ]
            )
        for png in self.out.glob("*.png"):
            self.assertEqual(png.read_bytes(), (next_map / png.name).read_bytes())
        with self.assertRaises(ValueError):
            sources.read_reference(self.out / "reference.tif", self.grid)

    def test_cache_hit_offline_miss_and_corruption(self):
        cache = self.root / "cache"
        with patch(
            "geobaker.sources.download", return_value=(self.bands, [])
        ) as remote:
            with self.assertRaises(ValueError):
                sources.cached(self.grid, cache, True)
            self.assertFalse(cache.exists())
            sources.cached(self.grid, cache)
            data, _ = sources.cached(self.grid, cache, True)
            np.testing.assert_equal(data, self.bands)
            next(cache.glob("*.tif")).write_bytes(b"broken")
            with self.assertRaises(ValueError):
                sources.cached(self.grid, cache, True)
            remote.assert_called_once()

    def test_interrupted_export_and_existing_folder(self):
        with (
            patch("geobaker.assets.derive", side_effect=OSError("disk full")),
            self.assertRaises(OSError),
        ):
            build(self.grid, self.bands, [], self.out)
        self.assertEqual(list(self.root.iterdir()), [])
        self.out.mkdir()
        with self.assertRaises(FileExistsError):
            build(self.grid, self.bands, [], self.out)

    def test_invalid_data(self):
        for index, val in ((1, 55), (2, -3), (0, np.inf)):
            copy = self.bands.copy()
            copy[index, 2, 1] = val
            with self.assertRaises(ValueError):
                validate(copy, self.grid)
        self.bands[1] = np.nan
        with self.assertRaises(ValueError):
            validate(self.bands, self.grid)
        with self.assertRaises(ValueError):
            Grid((179, 0, -179, 1), 512)
        with self.assertRaises(ValueError):
            demo(4097)

    def test_incomplete_local_args_never_fall_back_to_network(self):
        with (
            patch("geobaker.sources.download", side_effect=AssertionError),
            contextlib.redirect_stderr(io.StringIO()),
            self.assertRaises(SystemExit),
        ):
            main(
                [
                    "build",
                    "--bbox",
                    "0",
                    "0",
                    "1",
                    "1",
                    "--dem",
                    "x",
                    "-o",
                    str(self.out),
                ]
            )
        self.assertFalse(self.out.exists())

    def test_southwest_naming_and_half_open_edges(self):
        self.assertEqual(
            list(Grid((-1, -1, 1, 1), 4).tiles(3)), [(-3, -3), (0, -3), (-3, 0), (0, 0)]
        )
        self.assertIn("S03W003", sources.url_for(-3, -3, 3))
        self.assertIn("S01_00_W001", sources.url_for(-1, -1, 1))
        self.assertEqual(list(self.grid.tiles(1)), [(0, 0)])

    def test_verify_rejects_corruption_and_semantic_mismatch(self):
        build(self.grid, self.bands, [], self.out)
        self.assertEqual(main(["verify", str(self.out)]), 0)
        path = self.out / "water.png"
        Image.fromarray(np.zeros((4, 4), dtype="uint8")).save(path)
        from geobaker.verify import verify

        with self.assertRaisesRegex(ValueError, "Checksum mismatch"):
            verify(self.out)
        manifest = self.out / "sha256.json"
        checksums = json.loads(manifest.read_text(encoding="utf8"))
        checksums["water.png"] = sources.digest(path)
        manifest.write_text(json.dumps(checksums), encoding="utf8")
        with self.assertRaisesRegex(ValueError, "disagrees with reference"):
            verify(self.out)

    def test_remote_short_read_reopens_once(self):
        raw = np.zeros((4, 4), dtype="float32")
        error = rasterio.errors.RasterioIOError("short read")
        with (
            patch("geobaker.sources.rasterio.open") as opened,
            patch("geobaker.sources.read_cog", side_effect=[error, raw]),
        ):
            self.assertIs(
                sources.remote_block("https://example.invalid/dem.tif", self.grid, 0),
                raw,
            )
            self.assertEqual(opened.call_count, 2)
        with patch("geobaker.sources.rasterio.open", side_effect=error) as opened:
            with self.assertRaisesRegex(OSError, "No incomplete tile"):
                sources.remote_block("https://example.invalid/dem.tif", self.grid, 0)
            self.assertEqual(opened.call_count, 2)

    def test_constant_dem_and_zero_population(self):
        self.bands[0] = -28
        self.bands[2] = 0
        quality = build(self.grid, self.bands, [], self.out)
        self.assertEqual(quality["aligned_population_estimate"]["known"], 0)
        self.assertFalse(self.load("population").any())
        self.assertFalse(self.load("heightmap").any())
        self.assertEqual(main(["verify", str(self.out)]), 0)
