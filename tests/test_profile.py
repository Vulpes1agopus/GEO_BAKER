import json
import tempfile
import unittest
from pathlib import Path

import numpy as np
from geographiclib.geodesic import Geodesic
from rasterio.warp import transform

from geobaker.__main__ import main
from geobaker.grid import Grid, MetricGrid
from geobaker.pack import write_pack
from geobaker.profile import profile
from geobaker.sources import save_reference


class ProfileTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.line = self.root / "line.json"

    def write_line(self, *points):
        self.line.write_text(
            json.dumps({"type": "LineString", "coordinates": points}), encoding="utf8"
        )

    def test_water_and_missing_spans_between_sparse_samples(self):
        grid = Grid((0, -2, 4, 2), 4)
        data = np.full((3, 4, 4), 10, dtype="float32")
        data[0, 2] = (0, 455, np.nan, -28)
        data[1, 2] = (50, 80, np.nan, 50)
        ref = self.root / "reference.tif"
        save_reference(ref, grid, data, [{"dataset": "fixture"}])
        self.write_line((-0.5, 0), (4.5, 0))
        out = self.root / "result.json"
        main(
            [
                "profile",
                str(self.root),
                str(self.line),
                "--step-m",
                "700000",
                "-o",
                str(out),
            ]
        )
        result = json.loads(out.read_text(encoding="utf8"))
        self.assertEqual([p["lon"] for p in result["samples"]], [-0.5, 4.5])
        segments = result["segments"]
        self.assertEqual(
            [p["surface"] for p in segments],
            ["outside_package", "land", "water", "unknown", "land", "outside_package"],
        )
        metres = Geodesic.WGS84.Inverse(0, 0, 0, 1)["s12"]
        self.assertAlmostEqual(segments[2]["start_m"], 1.5 * metres, places=6)
        self.assertAlmostEqual(result["surface_length_m"]["water"], metres, places=6)
        self.assertFalse(segments[3]["elevation_valid"])
        self.assertEqual(result["sources"], [{"dataset": "fixture"}])
        self.assertAlmostEqual(
            sum(result["surface_length_m"].values()), result["length_m"]
        )
        pack = self.root / "map.gbk"
        write_pack(grid, data, [{"dataset": "fixture"}], pack)
        self.assertEqual(result, profile(pack, self.line, 700000))

    def test_zero_length_and_short_last_step(self):
        grid = Grid((0, -2, 4, 2), 4)
        data = np.full((3, 4, 4), 10, dtype="float32")
        ref = self.root / "reference.tif"
        save_reference(ref, grid, data, [])
        self.write_line((0.5, 0), (0.5, 0))
        zero = profile(ref, self.line, 500)
        self.assertEqual(zero["length_m"], 0)
        self.assertEqual(len(zero["samples"]), 1)
        self.assertEqual(zero["segments"], [])
        self.write_line((0.5, 0), (0.52, 0), (0.53, 0))
        result = profile(ref, self.line, 1000)
        dist = [r["distance_m"] for r in result["samples"]]
        self.assertEqual(dist[:-1], [0, 1000, 2000, 3000])
        self.assertEqual(dist[-1], result["length_m"])
        self.assertEqual(result["samples"][-1]["lon"], 0.53)
        with self.assertRaisesRegex(ValueError, "exceeds"):
            profile(ref, self.line, 0.00001)

    def test_utm_crosses_a_block_and_retains_water_elevation(self):
        grid = MetricGrid.centered((121.47, 31.23), (2.6, 0.2), 20)
        data = np.full((3, 10, 130), 50, dtype="float32")
        data[1, :, 128] = 80
        data[0, :, 128] = 455
        # Construct a short geographic line through both sides of the block seam.
        lons, lats = transform(
            grid.crs,
            "EPSG:4326",
            [grid.west + 127.5 * 20, grid.west + 129.5 * 20],
            [grid.north - 90] * 2,
        )
        self.write_line(*zip(lons, lats))
        pack = self.root / "utm.gbk"
        write_pack(grid, data, [], pack)
        result = profile(pack, self.line, 20)
        self.assertEqual(
            [p["surface"] for p in result["segments"]], ["land", "water", "land"]
        )
        self.assertEqual(result["samples"][1]["elevation_m"], 455)
        self.assertEqual(result["reference_pixel_m_at_map_center"], [20, 20])
