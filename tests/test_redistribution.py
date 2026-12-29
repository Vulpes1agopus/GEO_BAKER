import tempfile
import unittest
from pathlib import Path

import numpy as np
from PIL import Image

from geobaker import compile_map
from geobaker.assets import build
from geobaker.grid import Grid
from geobaker.population import game_density
from geobaker.stats import stats
from geobaker.verify import verify


class RedistributionTests(unittest.TestCase):
    def test_against_direct_distribution_at_high_latitude(self):
        grid = Grid((1, 60, 12, 89), 11)
        rng = np.random.default_rng(219)
        classes = rng.choice([10, 50, 80, np.nan], size=(11, 11))
        density = rng.random((11, 11)) * 1500
        density[2:5, 2:6] = np.nan
        area = grid.spacing()[2]
        land = np.isfinite(classes) & (classes != 80) & np.isfinite(density)
        for radius in (0, 1, 3, 15):
            expected = np.where(land, density, 0) * area
            moved = 0.0
            for y, x in np.argwhere((classes == 80) & np.isfinite(density)):
                s = np.s_[
                    max(0, y - radius) : y + radius + 1,
                    max(0, x - radius) : x + radius + 1,
                ]
                valid = land[s]
                if valid.any():
                    count = density[y, x] * area[y, 0]
                    expected[s][valid] += count / valid.sum()
                    moved += count
            actual, total = game_density(grid, classes, density, radius)
            np.testing.assert_allclose(actual * area, expected, atol=1e-7)
            self.assertAlmostEqual(total, moved, places=5)

    def test_export_reference_and_stats(self):
        grid = Grid((0, 0, 1, 1), 5)
        layers = np.zeros((3, 5, 5), dtype="float32")
        layers[1] = 80
        layers[1, 0, 0] = 50
        layers[2, 0, 1] = 20
        layers[2, 4, 4] = 30
        layers[2, 1, 1] = np.nan
        orig = layers.copy()
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp) / "map"
            q = build(grid, layers, [], folder, redistribute_pixels=1)
            verify(folder)
            np.testing.assert_equal(orig, layers)
            est = q["aligned_population_estimate"]
            self.assertGreater(est["unallocated_water"], 0)
            self.assertAlmostEqual(
                est["known"], est["game_land"] + est["unallocated_water"]
            )
            self.assertAlmostEqual(
                stats(folder)["regions"][0]["game_land_population"], est["game_land"]
            )
            self.assertEqual(
                stats(folder / "reference.tif")["regions"][0]["game_land_population"], 0
            )
            with Image.open(folder / "population.png") as image:
                self.assertEqual(np.count_nonzero(np.array(image)), 1)
            self.assertAlmostEqual(
                q["decoded_population_png_estimate"], est["game_land"]
            )

    def test_invalid_options_fail_before_download(self):
        for radius in [-1, 4097, True, 1.5]:
            with self.assertRaisesRegex(ValueError, "radius"):
                compile_map(
                    bbox=(0, 0, 1, 1), output="unused", redistribute_pixels=radius
                )
        with self.assertRaisesRegex(ValueError, "GBK1"):
            compile_map(
                bbox=(0, 0, 1, 1),
                output="unused",
                redistribute_pixels=1,
                pack_options={},
            )
