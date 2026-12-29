import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import numpy as np
import rasterio
from rasterio.transform import from_bounds

from geobaker.__main__ import main
from geobaker.conservative import allocate_population
from geobaker.grid import Grid, MetricGrid
from geobaker.profile import profile
from geobaker.recipe import build_recipe, lock_recipe, plan_recipe, verify_release
from geobaker.stats import stats


class RecipeTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.recipe = self.root / "recipe.json"
        self.locked = self.root / "locked.json"
        self.output = self.root / "release"
        self.doc = {
            "schema": "geobaker.recipe/1",
            "grid": {"bbox": [0, 0, 0.01, 0.01], "resolution": 4},
            "sources": {
                name: {
                    "path": name + ".tif",
                    "dataset": name,
                    "version": "fixture",
                    "unit": unit,
                }
                for name, unit in [
                    ("dem", "m"),
                    ("landcover", "worldcover"),
                    ("population", "people/cell"),
                ]
            },
            "output": {"pack": {"strategy": "fixed"}},
        }
        for name, values in {
            "dem": np.array([[0, 455], [-28, 15]], dtype="float32"),
            "landcover": np.array([[50, 80], [10, 50]], dtype="float32"),
            "population": np.array([[120, 0], [np.nan, 80]], dtype="float32"),
        }.items():
            self.write(name, values, bounds=(0, 0, 0.02, 0.02))
        self.save_recipe()

    def write(self, name, values, bounds, crs="EPSG:4326"):
        shape = values.shape
        path = self.root / (name + ".tif")
        with rasterio.open(
            path,
            "w",
            driver="GTiff",
            count=1,
            dtype="float32",
            height=shape[0],
            width=shape[1],
            crs=crs,
            nodata=np.nan,
            transform=from_bounds(*bounds, shape[1], shape[0]),
        ) as ds:
            ds.write(values, 1)
        return path

    def save_recipe(self):
        self.recipe.write_text(json.dumps(self.doc), encoding="utf8")

    def test_source_cell_quarter_counts_and_density(self):
        grid = Grid((0, 0.01, 0.005, 0.015), 2)
        path = self.root / "population.tif"
        with rasterio.open(path) as src:
            results, support, balance = allocate_population(src, grid, "people/cell")
            self.assertAlmostEqual(balance["expected_inside_population"], 30, places=5)
            self.assertAlmostEqual(
                balance["outside_target_in_source_window_people"], 170, places=5
            )
            self.assertAlmostEqual(
                float(np.sum(results * grid.spacing()[2])), 30, places=5
            )
            self.assertTrue(np.all(support == 1))
        src_grid = Grid((0, 0, 0.02, 0.02), 2)
        raw = np.array([[120, 0], [np.nan, 80]], dtype="float32")
        den = self.write("density", raw / src_grid.spacing()[2], (0, 0, 0.02, 0.02))
        with rasterio.open(den) as src:
            equivalent, _, _ = allocate_population(src, grid, "people/km2")
        np.testing.assert_allclose(equivalent, results, rtol=1e-6)

    def test_reproject_counts_from_mollweide_source(self):
        grid = MetricGrid.centered((0, 0.01), (1.2, 0.8), 100)
        path = self.write(
            "counts", np.full((20, 20), 3), (0, 0, 2000, 2000), crs="ESRI:54009"
        )
        with rasterio.open(path) as source:
            density, support, balance = allocate_population(source, grid, "people/cell")
        self.assertGreater(balance["output_population"], 0)
        self.assertLess(abs(balance["roundoff_and_geometry_residual_people"]), 0.001)
        self.assertAlmostEqual(
            balance["source_window_people"],
            balance["outside_target_in_source_window_people"]
            + balance["expected_inside_population"],
        )
        self.assertTrue(np.any((support > 0) & (support < 1)))
        np.testing.assert_array_equal(support > 0, np.isfinite(density))

    def test_recipe_is_offline_portable_and_publishes_verified_region(self):
        # Include all four population cells, so that missing support and true zero survive.
        self.doc["grid"]["bbox"] = [0, 0, 0.02, 0.02]
        self.save_recipe()
        with patch(
            "socket.socket.connect", side_effect=AssertionError("network disabled")
        ):
            main(["lock", str(self.recipe), "-o", str(self.locked)])
            before = set(self.root.iterdir())
            plan = plan_recipe(self.locked)
            self.assertEqual(before, set(self.root.iterdir()))
            self.assertEqual(plan["network"], "forbidden")
            main(["build-recipe", str(self.locked), "-o", str(self.output)])
            main(["verify", str(self.output)])
        result = verify_release(self.output)
        self.assertEqual(
            result["bytes"],
            sum(p.stat().st_size for p in self.output.rglob("*") if p.is_file()),
        )
        manifest = (self.output / "manifest.json").read_text(encoding="utf8")
        self.assertNotIn(str(self.root).replace("\\", "\\\\"), manifest)
        report = stats(self.output)["regions"][0]
        self.assertEqual(report["population_status"], "partial")
        self.assertAlmostEqual(report["population_estimate"], 200, places=4)
        self.assertIn(
            "population-support.tif",
            (self.output / "map" / "sha256.json").read_text(encoding="utf8"),
        )
        line = self.root / "line.json"
        line.write_text(
            '{"type":"LineString","coordinates":[[0.001,0.011],[0.019,0.011]]}',
            encoding="utf8",
        )
        self.assertIn(
            "water", profile(self.output / "region.gbk", line, 500)["surface_length_m"]
        )
        extra = self.output / "map" / "corrupted.png"
        extra.write_bytes(b"junk")
        with self.assertRaisesRegex(ValueError, "checksum"):
            verify_release(self.output)

    def test_interrupted_publication_and_identical_repeat(self):
        self.doc["grid"]["bbox"] = [0, 0, 0.02, 0.02]
        self.save_recipe()
        lock_recipe(self.recipe, self.locked)
        preexisting = self.root / "preexisting"
        build_recipe(self.locked, preexisting)
        manifest = verify_release(preexisting)
        old = (preexisting / "manifest.json").read_bytes()
        with (
            patch("geobaker.recipe.pack", side_effect=OSError("simulated disk full")),
            self.assertRaisesRegex(OSError, "disk full"),
        ):
            build_recipe(self.locked, self.output)
        self.assertFalse(self.output.exists())
        self.assertEqual((preexisting / "manifest.json").read_bytes(), old)
        self.assertEqual(verify_release(preexisting), manifest)
        self.assertEqual(build_recipe(self.locked, self.output), manifest)
        with self.assertRaises(FileExistsError):
            build_recipe(self.locked, self.output)

    def test_change_or_missing_source_fails_without_writes(self):
        lock_recipe(self.recipe, self.locked)
        (self.root / "dem.tif").unlink()
        (self.root / "population.tif").write_bytes(b"changed")
        before = set(self.root.iterdir())
        with (
            patch("socket.socket.connect", side_effect=AssertionError),
            self.assertRaisesRegex(
                ValueError, "dem: missing.*population: SHA-256 mismatch"
            ),
        ):
            build_recipe(self.locked, self.output)
        self.assertEqual(before, set(self.root.iterdir()))

    def test_whole_release_budget_failure_leaves_no_output(self):
        self.doc["grid"]["bbox"] = [0, 0, 0.02, 0.02]
        self.doc["output"]["max_bytes"] = 256
        self.save_recipe()
        lock_recipe(self.recipe, self.locked)
        before = set(self.root.iterdir())
        with self.assertRaisesRegex(ValueError, "recorded byte budget"):
            build_recipe(self.locked, self.output)
        self.assertEqual(before, set(self.root.iterdir()))
