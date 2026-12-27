import contextlib
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import numpy as np
from PIL import Image

from geo_baker_pkg import core, pipeline
from geo_baker_pkg import io as storage
from tools import geo_inspect, visualize


class ExportTests(unittest.TestCase):
    def setUp(self):
        self.stack = contextlib.ExitStack()
        self.addCleanup(self.stack.close)
        self.root = Path(self.stack.enter_context(tempfile.TemporaryDirectory()))
        for module in (storage, pipeline, geo_inspect):
            self.stack.enter_context(mock.patch.object(module, "TILE_DIR", self.root))
        self.stack.enter_context(contextlib.redirect_stdout(io.StringIO()))

    def test_north_up_mask_negative_land_and_labels(self):
        # NW below sea level, NE water, SW and SE land. Population leaf
        # deliberately covers all four terrain quadrants.
        def leaf(h, z=core.ZONE_NATURAL):
            return core.encode_leaf_node_qtr6(h, z)
        raw = (core.encode_branch_node_16(5) + leaf(-28) + leaf(0, core.ZONE_WATER)
               + leaf(0) + leaf(90, core.ZONE_FOREST))
        (self.root / "1_2.qtree").write_bytes(core.wrap_terrain_tile(raw, "qtr6"))
        (self.root / "1_2.pop").write_bytes(core.encode_pop_leaf_node(858, 1))
        args = ["visualize", "export-map-assets", "--bbox", "2", "1", "3", "2",
                "--resolution", "16", "-o", str(self.root)]
        with mock.patch.object(sys, "argv", args):
            visualize.main()
        with Image.open(self.root / "geobaker_water_mask.png") as image:
            mask = np.array(image)
        self.assertTrue(np.all(mask[:8, 8:] == 255))
        self.assertEqual(int(np.count_nonzero(mask)), 64)
        for suffix in ("population_log_u16", "urban_index"):
            with Image.open(self.root / f"geobaker_{suffix}.png") as image:
                values = np.array(image)
            self.assertTrue(np.all(values[mask == 255] == 0))
            self.assertTrue(np.all(values[mask == 0] > 0))
        meta = json.loads((self.root / "geobaker_metadata.json").read_text())
        self.assertEqual(meta["heightmap"]["min_elevation_m"], -28)
        self.assertEqual(meta["zone_index"]["values"]["2"], "Forest")
        self.assertEqual(meta["urban_index"]["values"]["1"], "Residential")
        self.assertGreater(storage.query_population(2.8, 1.8)["pop_density"], 0)

    def test_qtr6_bake_loose_packed_and_cache_freshness(self):
        dem = np.full((32, 32), -28, dtype=np.float32)
        zone = np.ones((32, 32), dtype=np.uint8)
        pop = np.full_like(dem, 110)
        with mock.patch.object(pipeline, "DEFAULT_TERRAIN_CODEC", "qtr6"):
            result = pipeline._compute_tile(2, 1, dem, pop, zone, zone)
        self.assertEqual(result["status"], "ok")
        terrain, population = self.root / "terrain.dat", self.root / "population.dat"
        storage.pack_tiles(terrain)
        storage.pack_population(population)
        a = storage.query_elevation_pack(2.3, 1.6, terrain)
        self.assertEqual(a["elevation"], -28)
        self.assertEqual(a, storage.query_elevation(2.3, 1.6))
        self.assertEqual(storage.query_population_pack(2.3, 1.6, population),
                         storage.query_population(2.3, 1.6))
        reader = storage.TileReader()
        self.assertEqual(reader.query_elevation(2.3, 1.6), a)
        (self.root / "1_2.qtree").write_bytes(core.WATER_BYTE)
        self.assertEqual(storage.query_elevation(2.3, 1.6)["zone"], core.ZONE_WATER)

    def test_inspection_preserves_data_and_clears_stale_failure_list(self):
        land = core.encode_leaf_node_16(100, 1)
        (self.root / "1_2.qtree").write_bytes(land)
        out = self.root / "failed.txt"
        args = ["inspect", "validate", "--failed-list", str(out), "--fix-ocean"]
        with mock.patch.object(sys, "argv", args), mock.patch.object(geo_inspect, "is_likely_ocean", return_value=True):
            geo_inspect.main()
            self.assertEqual(out.read_text().strip(), "1,2")
            (self.root / "1_2.pop").write_bytes(core.encode_pop_leaf_node(30, 1))
            geo_inspect.main()
        self.assertEqual(out.read_text(), "")
        self.assertEqual((self.root / "1_2.qtree").read_bytes(), land)
