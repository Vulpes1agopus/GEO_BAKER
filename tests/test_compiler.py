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

from geobaker import compile_map, sources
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

    def test_source_selection_cache_and_offline_isolation(self):
        root = self.root / "cache"
        opts = {
            "dem_source": "gedtm30",
            "cover_year": 2020,
            "population_source": "worldpop-100m",
            "population_year": 2015,
        }

        def fake(url, bounds, shape, year):
            self.assertIn("100m", url)
            self.assertEqual(year, 2015)
            return np.ones(shape, dtype="float32") * 50, url

        with (
            patch.object(sources, "remote_block", side_effect=self.bands[:2]) as remote,
            patch.object(sources, "_population_tile", side_effect=fake),
        ):
            layers, meta = sources.cached(self.grid, root, **opts)
        self.assertEqual(remote.call_args_list[0].args[0], sources.GEDTM)
        self.assertIn("2020_v100", remote.call_args_list[1].args[0])
        self.assertEqual(meta[2]["year"], 2015)
        np.testing.assert_allclose(layers[2], 50)
        with patch.object(sources, "download", side_effect=AssertionError):
            np.testing.assert_equal(
                layers, sources.cached(self.grid, root, True, **opts)[0]
            )
            for key in opts:
                other = opts.copy()
                other.pop(key)
                with self.assertRaisesRegex(ValueError, "Offline"):
                    sources.cached(self.grid, root, True, **other)

    def test_mosaic_before_population_averaging(self):
        def fake(url, bounds, shape, year):
            return np.full(shape, 10 if bounds[0] == 0 else 20, dtype="float32"), url

        with patch.object(sources, "_population_tile", side_effect=fake) as call:
            result, _ = sources.population(
                Grid((0, 0, 2, 0.01), 2), "worldpop-100m", 2020
            )
        self.assertEqual(call.call_count, 2)
        np.testing.assert_allclose(result[:, 0], 10)
        np.testing.assert_allclose(result[:, 1], 10 + 352 / 120, rtol=1e-5)

    def test_aspect_local_and_hybrid(self):
        path = self.write("aspect.tif", self.bands[2])
        a = self.write("dem.tif", self.bands[0])
        b = self.write("cover.tif", self.bands[1])
        with patch.object(sources, "population", side_effect=AssertionError):
            compile_map(
                bbox=self.grid.bounds,
                resolution=4,
                output=self.out,
                dem=a,
                landcover=b,
                population=path,
                population_source="aspect",
                offline=True,
            )
            data, meta = sources.read_reference(self.out / "reference.tif", self.grid)
            np.testing.assert_allclose(data[2], self.bands[2] * 100)
            self.assertEqual(meta[2]["input_unit"], "people/ha")
            opts = {"population_source": "aspect", "population_file": path}
            with patch.object(sources, "remote_block", side_effect=self.bands[:2]):
                mixed, _ = sources.cached(self.grid, self.root, **opts)
            np.testing.assert_equal(data, mixed)
            self.write("aspect.tif", self.bands[2] + 1)
            with self.assertRaisesRegex(ValueError, "Offline"):
                sources.cached(self.grid, self.root, True, **opts)

    def test_ghsl_requires_mollweide_count_grid(self):
        grid = Grid((0, 0, 0.002, 0.002), 4)
        path = self.write("wrong.tif", self.bands[2])
        with self.assertRaisesRegex(ValueError, "Mollweide"):
            sources.local_population(grid, path, "ghs-pop-100m")
        with rasterio.open(
            path,
            "w",
            driver="GTiff",
            crs="ESRI:54009",
            count=1,
            width=4,
            height=4,
            dtype="float32",
            transform=from_bounds(0, 0, 400, 400, 4, 4),
        ) as ds:
            ds.write(np.full((4, 4), 3, dtype="float32"), 1)
        data, _ = sources.local_population(grid, path, "ghs-pop-100m")
        np.testing.assert_allclose(data, 300)

    def test_invalid_selection_before_network(self):
        with patch.object(sources, "download", side_effect=AssertionError):
            for opts in [
                {"population_year": 2022},
                {"population_source": "aspect"},
                {"reference": "x", "cover_year": 2020},
                {"population": "x", "population_source": "worldpop-100m"},
                {
                    "population_source": "aspect",
                    "population": "x",
                    "population_year": 2010,
                },
            ]:
                with self.assertRaises(ValueError):
                    compile_map(bbox=self.grid.bounds, output=self.out, **opts)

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

    def test_verify_rejects_changed_slope_value_with_updated_hash(self):
        from geobaker.verify import verify

        bands = np.empty((3, 4, 4), dtype="float32")
        bands[0] = np.arange(4) * 1000
        bands[1] = 50
        bands[2] = 100
        build(self.grid, bands, [], self.out)
        path = self.out / "slope.png"
        with Image.open(path) as img:
            values = np.array(img, dtype="uint16")
        self.assertGreater(values[1, 1], 0)
        values[1, 1] = 0
        Image.fromarray(values).save(path)
        manifest = self.out / "sha256.json"
        checksums = json.loads(manifest.read_text(encoding="utf8"))
        checksums[path.name] = sources.digest(path)
        manifest.write_text(json.dumps(checksums), encoding="utf8")
        with self.assertRaisesRegex(ValueError, "reference: slope"):
            verify(self.out)

    def test_failed_native_read_uses_segmented_transfer(self):
        raw = np.zeros((4, 4), dtype="float32")
        url = "https://example.invalid/dem.tif"
        error = rasterio.errors.RasterioIOError("short read")
        with (
            patch("geobaker.sources.rasterio.open"),
            patch("geobaker.sources.read_cog", side_effect=error),
            patch("geobaker.sources._read_segmented", return_value=raw) as segmented,
        ):
            self.assertIs(sources.remote_block(url, self.grid, 0), raw)
            segmented.assert_called_once_with(url, self.grid, 0)
        with (
            patch("geobaker.sources.rasterio.open", side_effect=error),
            patch("geobaker.sources._read_segmented", side_effect=OSError("bad range")),
            self.assertRaisesRegex(OSError, "No incomplete tile"),
        ):
            sources.remote_block(url, self.grid, 0)

    def test_constant_dem_and_zero_population(self):
        self.bands[0] = -28
        self.bands[2] = 0
        quality = build(self.grid, self.bands, [], self.out)
        self.assertEqual(quality["aligned_population_estimate"]["known"], 0)
        self.assertFalse(self.load("population").any())
        self.assertFalse(self.load("heightmap").any())
        self.assertEqual(main(["verify", str(self.out)]), 0)
