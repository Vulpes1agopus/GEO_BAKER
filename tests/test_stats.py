import json
import tempfile
import unittest
from pathlib import Path

import numpy as np

from geobaker.__main__ import main
from geobaker.grid import Grid
from geobaker.pack import write_pack
from geobaker.sources import save_reference
from geobaker.stats import stats

try:
    from shapely.geometry import MultiPolygon, Polygon, box, mapping
except ImportError:
    box = None


class StatsTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.ref = self.root / "reference.tif"
        self.grid = Grid((0, 0, 4, 4), 4)
        self.data = np.full((3, 4, 4), 10, dtype="float32")
        self.data[1, 0] = [50, 80, np.nan, 10]
        self.data[2, 3] = np.nan
        self.data[2, 1] = 0
        save_reference(self.ref, self.grid, self.data, [])
        self.csv = self.root / "poi.csv"
        self.csv.write_text(
            "lon,lat,category\n0.5,3.5,hospital\n1.5,1.5,school\n7,7,school\n"
        )

    def zones(self, *geoms):
        p = self.root / "zones.json"
        p.write_text(
            json.dumps(
                {
                    "type": "FeatureCollection",
                    "features": [
                        {
                            "type": "Feature",
                            "properties": {"name": str(i)},
                            "geometry": mapping(g),
                        }
                        for i, g in enumerate(geoms)
                    ],
                }
            )
        )
        return p

    def test_map(self):
        out = self.root / "out.json"
        main(
            [
                "stats",
                str(self.root),
                "--places",
                "--facilities",
                str(self.csv),
                "-o",
                str(out),
            ]
        )
        r = json.loads(out.read_text(encoding="utf8"))["regions"][0]
        a = self.grid.spacing()[2][:, 0]
        self.assertAlmostEqual(r["area_km2"], 4 * a.sum())
        self.assertAlmostEqual(r["population_estimate"], 40 * (a[0] + a[2]))
        self.assertAlmostEqual(r["game_land_population"], 20 * a[0] + 40 * a[2])
        self.assertAlmostEqual(r["population_unknown_cover"], 10 * a[0])
        self.assertAlmostEqual(r["population_on_water"], 10 * a[0])
        self.assertEqual(r["facility_count"], 2)
        self.assertEqual(len(r["place_points"]), r["place_point_count"])

    @unittest.skipUnless(box, "requires shapely")
    def test_pack_and_polygons(self):
        p = self.zones(
            Polygon(box(0, 0, 4, 4).exterior, [box(1, 1, 3, 3).exterior]),
            MultiPolygon([box(0, 0, 1, 1), box(2, 2, 3, 3)]),
            box(0, 0, 1, 1),
            box(0, 2, 4, 3),
            box(3, 3, 6, 6),
            box(6, 6, 7, 7),
        )
        package = self.root / "map.gbk"
        write_pack(self.grid, self.data, [], package)
        a = stats(self.ref, p, True, self.csv)
        self.assertEqual(a, stats(package, p, True, self.csv))
        rows = a["regions"]
        self.assertEqual([r["pixels"] for r in rows], [12, 2, 1, 4, 1, 0])
        self.assertEqual(rows[0]["facilities_by_category"], {"hospital": 1})
        self.assertIsNone(rows[2]["population_estimate"])
        self.assertEqual(rows[3]["population_estimate"], 0)
        self.assertEqual(rows[4]["status"], "partial")
        self.assertEqual(rows[5]["status"], "no_pixel_centers")

    @unittest.skipUnless(box, "requires shapely")
    def test_fractional_area_and_dissolved_population(self):
        # The first geometry misses the pixel center but occupies 1/4 of an inhabited cell.
        # Two independent polygons overlap by 1/8 of that same cell.
        p = self.zones(box(0, 1, 0.25, 2), box(0.125, 1, 0.375, 2))
        expected = 10 * self.grid.spacing()[2][2, 0]
        report = stats(self.ref, p, area_weighted=True, union=True)
        for r in report["regions"]:
            self.assertAlmostEqual(r["population_estimate"], expected * 0.25)
            self.assertEqual(r["population_coverage_fraction"], 1)
        self.assertAlmostEqual(report["union"]["population_estimate"], expected * 0.375)
        self.assertEqual(stats(self.ref, p)["regions"][0]["pixels"], 0)
        pack = self.root / "area.gbk"
        write_pack(self.grid, self.data, [], pack)
        self.assertEqual(report, stats(pack, p, area_weighted=True, union=True))

    @unittest.skipUnless(box, "requires shapely")
    def test_area_holes_and_missing_support(self):
        p = self.zones(
            Polygon(box(0, 0, 2, 2).exterior, [box(0.25, 1.25, 0.75, 1.75).exterior])
        )
        known_area = self.grid.spacing()[2][2, 0] * 1.75
        total = known_area + self.grid.spacing()[2][3, 0] * 2
        r = stats(self.ref, p, area_weighted=True)["regions"][0]
        self.assertAlmostEqual(r["area_km2"], total)
        self.assertAlmostEqual(r["population_estimate"], known_area * 10)
        self.assertAlmostEqual(r["population_coverage_fraction"], known_area / total)
        self.assertEqual(r["population_status"], "partial")

    @unittest.skipUnless(box, "requires shapely")
    def test_bad_region(self):
        with self.assertRaises(ValueError):
            stats(self.root, self.zones(box(-170, 0, 170, 2)))

    def test_bad_points(self):
        self.csv.write_text("lon,lat\n5,nan\n")
        with self.assertRaises(ValueError):
            stats(self.root, facilities=self.csv)
