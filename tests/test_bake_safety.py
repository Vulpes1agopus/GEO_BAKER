import contextlib
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import numpy as np

from geo_baker_pkg import cli, core, pipeline


class BakeSafetyTests(unittest.TestCase):
    def setUp(self):
        self.stack = contextlib.ExitStack()
        self.addCleanup(self.stack.close)
        self.root = Path(self.stack.enter_context(tempfile.TemporaryDirectory()))
        self.tiles = self.root / "tiles"
        self.stack.enter_context(mock.patch.object(pipeline, "TILE_DIR", self.tiles))
        self.stack.enter_context(mock.patch.object(pipeline, "_land_tile_cache", set()))

    def cli(self, *args):
        with mock.patch.object(sys, "argv", ["geo-baker", *args]), \
                contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()), \
                mock.patch.object(cli, "setup_logging"), mock.patch("logging.basicConfig"):
            cli.main()

    def test_preview_and_offline_are_local_read_only(self):
        tasks = self.root / "tasks.txt"
        tasks.write_text("1,1\n2,2\n")
        manifest = self.root / "manifest.jsonl"
        for name in ("_rank_dem_sources_main", "_build_land_tile_set", "_run_tile_batch",
                     "_concurrent_download", "_download_esa", "_write_water"):
            self.stack.enter_context(mock.patch.object(pipeline, name, side_effect=AssertionError(name)))
        for flag in ("--dry-run", "--offline"):
            self.cli("--global", flag, "--split", "2/1")
            self.cli("--bbox", "117", "40", "116", "39", flag)
            if flag == "--offline":
                with self.assertRaises(SystemExit) as error:
                    self.cli("--tile", "116,39", flag)
                self.assertEqual(error.exception.code, 1)
            else:
                self.cli("--tile", "116,39", flag)
            self.cli("--rebake-list", str(tasks), "--direct-rebake", flag,
                     "--rebake-manifest", str(manifest))
        self.cli("--retry-errors", "--dry-run")
        with self.assertRaises(SystemExit):
            self.cli("--pack", "--dry-run")
        with self.assertRaises(SystemExit):
            self.cli("--fix-coastal", "--offline")
        self.assertFalse(manifest.exists())
        self.assertFalse(self.tiles.exists())

    def test_cli_respects_explicit_controls(self):
        with mock.patch.object(cli, "bake_tile", return_value={"status": "ok"}) as tile:
            self.cli("--tile", "116,39", "--bake-ocean", "--no-data-water")
            tile.assert_called_once_with(39, 116, offline=False, max_conn=120,
                                         skip_ocean=False, no_data_water=True)
        with mock.patch.object(cli, "bake_global") as glob:
            self.cli("--global", "--no-skip-existing")
            self.assertFalse(glob.call_args.kwargs["skip_existing"])
        for args in [("--tile", "180,1"), ("--global", "--split", "1/0"),
                     ("--global", "--bbox", "1", "2", "3", "4")]:
            with self.assertRaises(SystemExit):
                self.cli(*args)

    def test_grid_plan_matches_batch_and_checks_both_layers(self):
        self.tiles.mkdir()
        (self.tiles / "1_1.qtree").write_bytes(core.encode_leaf_node_16(1, 1))
        (self.tiles / "1_1.pop").write_bytes(core.encode_pop_leaf_node(5, 1))
        (self.tiles / "3_1.qtree").write_bytes(core.encode_leaf_node_16(1, 1))
        (self.tiles / "3_1.pop").write_bytes(b"")
        self.assertEqual(pipeline.bake_global(split=(3, 2), dry_run=True)["total"], 21600)
        args = (2, 1, 5, 1)
        plan = pipeline.bake_region(*args, split=(2, 1), dry_run=True)
        self.assertEqual(plan, {"total": 2, "pending": 1})
        self.assertEqual(pipeline.bake_region(*args, offline=True)["no_data"], 3)
        with mock.patch.object(pipeline, "_run_tile_batch") as batch:
            pipeline.bake_region(*args, split=(2, 1))
            self.assertEqual(batch.call_args.args[0], [(1, 3)])
            pipeline.retry_errors()
            self.assertEqual(batch.call_args.args[0], [(1, 3)])

    def test_malformed_tree_cannot_overwrite_existing_layers(self):
        self.tiles.mkdir()
        paths = [self.tiles / ("1_1." + ext) for ext in ("qtree", "pop")]
        for f in paths:
            f.write_bytes(b"old")
        data = np.ones((8, 8), dtype=np.float32)
        zone = np.ones((8, 8), dtype=np.uint8)
        with mock.patch.object(pipeline, "build_adaptive_pop_tree", return_value=b"bad"):
            with self.assertRaises(ValueError):
                pipeline._compute_tile(1, 1, data, data, zone, zone)
        self.assertEqual([p.read_bytes() for p in paths], [b"old", b"old"])

    def test_missing_sources_do_not_erase_previous_tile(self):
        self.tiles.mkdir()
        path = self.tiles / "1_1.qtree"
        path.write_bytes(core.encode_leaf_node_16(14, 1))
        dem = np.ones((32, 32), dtype=np.float32)
        island = np.zeros_like(dem, dtype=np.uint8)
        island[3, 5] = 30
        for data in [(None, dem, island), (dem, None, island), (dem, dem, None)]:
            with mock.patch.object(pipeline, "_concurrent_download", return_value=data):
                r = pipeline.bake_tile(1, 1, skip_ocean=False)
            self.assertEqual(r["status"], "no_data")
            self.assertEqual(path.read_bytes(), core.encode_leaf_node_16(14, 1))

    def test_island_is_not_converted_to_water_placeholder(self):
        dem = np.ones((32, 32), dtype=np.float32)
        island = np.full_like(dem, 80, dtype=np.uint8)
        island[3, 5] = 30
        with mock.patch.object(pipeline, "is_likely_ocean", return_value=True), \
                mock.patch.object(pipeline, "_download_esa", return_value=island), \
                mock.patch.object(pipeline, "_concurrent_download", return_value=(dem, dem.copy(), island)), \
                mock.patch.object(pipeline, "_compute_tile", return_value={"status": "ok"}) as compute:
            self.assertEqual(pipeline.bake_tile(1, 1)["status"], "ok")
            self.assertTrue(np.any(compute.call_args.args[4] == core.ZONE_NATURAL))
            self.assertFalse(self.tiles.exists())

    def test_terrarium_is_north_up_and_requests_each_xyz_once(self):
        rows = np.broadcast_to(np.arange(256, dtype=np.float32)[:, None], (256, 256))
        def source(zoom, x, y):
            return rows + y * 256
        with mock.patch.object(pipeline, "_fetch_terrarium_tile", side_effect=source) as fetch:
            dem = pipeline._download_terrarium_dem(39, 116, target_size=64)
            self.assertTrue(np.all(np.diff(dem[:, 0]) > 0))
            self.assertLessEqual(fetch.call_count, 24)
        with mock.patch.object(pipeline, "_fetch_terrarium_tile", return_value=None) as fetch:
            self.assertIsNone(pipeline._download_terrarium_dem(39, 116, target_size=64))
            self.assertEqual(fetch.call_count, len({c.args for c in fetch.call_args_list}))

    def test_coastal_fix_uses_city_instead_of_center(self):
        self.tiles.mkdir()
        city_list = self.root / "cities.json"
        city_list.write_text(json.dumps([{"la": -0.8, "lo": 1.1, "n": "City"}]))
        water = core.encode_leaf_node_16(0, core.ZONE_WATER)
        land = core.encode_leaf_node_16(10, core.ZONE_NATURAL)
        (self.tiles / "1_-1.qtree").write_bytes(core.encode_branch_node_16(5) + land * 2 + water + land)
        (self.tiles / "1_-1.pop").write_bytes(core.encode_pop_leaf_node(900, 1))
        with mock.patch.object(pipeline, "_run_tile_batch") as batch:
            self.assertEqual(pipeline.fix_coastal_batch(city_list, dry_run=True), [(-1, 1)])
            batch.assert_not_called()

    def test_max_depth_is_a_hard_limit(self):
        data = np.ones((128, 128), dtype=np.float32)
        z = np.ones_like(data, dtype=np.uint8)
        for depth, n in [(0, 1), (1, 5), (2, 21)]:
            self.assertEqual(len(core.build_adaptive_tree(data, z, max_depth=depth)) // 2, n)

    def test_failed_tile_with_no_files_is_retried_and_success_clears_marker(self):
        with mock.patch.object(pipeline, "_bake_tile_core", return_value={"status": "no_data"}):
            pipeline.bake_tile(2, 1)
        marker = self.tiles / ".retry" / "1_2.retry"
        self.assertTrue(marker.is_file())
        with mock.patch.object(pipeline, "_run_tile_batch") as batch:
            pipeline.retry_errors()
            self.assertEqual(batch.call_args.args[0], [(2, 1)])
        with mock.patch.object(pipeline, "_bake_tile_core", return_value={"status": "ok"}):
            pipeline.bake_tile(2, 1)
        self.assertFalse(marker.exists())

    def test_batch_counts_worker_failures_and_keeps_retry_coordinates(self):
        import time
        from concurrent.futures import ThreadPoolExecutor

        def worker(lat, lon, *args):
            if lon == 1:
                raise RuntimeError("worker failed")
            return {"status": "ok"}

        with mock.patch.object(pipeline, "ProcessPoolExecutor", ThreadPoolExecutor), \
                mock.patch.object(pipeline, "_bake_tile_worker", worker), \
                contextlib.redirect_stdout(io.StringIO()), self.assertLogs("geo_baker", level="ERROR"):
            stats = pipeline._run_tile_batch([(1, i) for i in range(12)], 2, 1, time.time(), "TEST")
        self.assertEqual((stats["error"], stats["ok"]), (1, 11))
        self.assertTrue((self.tiles / ".retry" / "1_1.retry").is_file())

    def test_no_coverage_does_not_replace_a_previous_land_tile(self):
        self.tiles.mkdir()
        f = self.tiles / "1_2.qtree"
        f.write_bytes(core.encode_leaf_node_qtr6(21, 1))
        data = np.ones((8, 8), dtype=np.float32)
        with mock.patch.object(pipeline, "_concurrent_download", return_value=(data, data, data * 0)):
            self.assertEqual(pipeline.bake_tile(2, 1, skip_ocean=False)["status"], "no_data")
        self.assertEqual(f.read_bytes(), core.encode_leaf_node_qtr6(21, 1))
