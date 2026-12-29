import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import numpy as np
import rasterio
from rasterio.warp import transform

from geobaker import MapReader, compile_map, pack
from geobaker.__main__ import main
from geobaker.grid import MetricGrid
from geobaker.pack import write_pack
from geobaker.sources import read_reference
from geobaker.stats import stats
from geobaker.verify import verify


class MetricTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.center = (121.47, 31.23)
        self.grid = MetricGrid.centered(self.center, (1.2, 0.8), 20)
        self.out = self.root / "output"

    def test_center_hemisphere_and_dimensions(self):
        for center, code in [(self.center, 32651), ((151, -33), 32756)]:
            g = MetricGrid.centered(center, (1, 2), 10)
            self.assertEqual(g.crs, f"EPSG:{code}")
            x, y = g.west + g.pixel * g.width / 2, g.north - g.pixel * g.height / 2
            lon, lat = transform(g.crs, "EPSG:4326", [x], [y])
            np.testing.assert_allclose([lon[0], lat[0]], center, atol=1e-8, rtol=0)
            self.assertEqual((g.width, g.height), (100, 200))

    def test_invalid_geometry_and_pack(self):
        with patch("geobaker.sources.download", side_effect=AssertionError):
            for options in [
                {"bbox": (1, 2, 3, 4)},
                {"resolution": 20},
                {"size_km": (1.015, 1)},
                {"meters_per_pixel": 0},
                {"center": (0, 89)},
                {"center": (179.9999, 0)},
                {"size_km": None},
            ]:
                params = {
                    "center": self.center,
                    "size_km": (1, 2),
                    "meters_per_pixel": 10,
                }
                params.update(options)
                with self.assertRaises(ValueError):
                    compile_map(output=self.out, **params)

    def test_remote_window_and_cache(self):
        from geobaker import sources

        grid = self.grid
        with (
            rasterio.MemoryFile() as mem,
            mem.open(
                driver="GTiff",
                count=1,
                dtype="float32",
                height=64,
                width=64,
                crs="EPSG:4326",
                transform=rasterio.transform.from_bounds(
                    121.45, 31.21, 121.49, 31.25, 64, 64
                ),
            ) as ds,
        ):
            ds.write(np.full((64, 64), 50, dtype="float32"), 1)
            cover = sources.read_cog(ds, grid, 1)
            np.testing.assert_equal(cover, np.full((40, 60), 50))
        with patch.object(
            sources,
            "_population_tile",
            side_effect=lambda u, b, shape, y: (np.full(shape, 100), u),
        ):
            density, _ = sources.population(grid, "worldpop-100m", 2020)
            np.testing.assert_allclose(density, 100)
        with patch.object(
            sources, "download", return_value=(np.stack([cover, cover, density]), [])
        ) as fetch:
            sources.cached(grid, self.root)
            sources.cached(grid, self.root, True)
            with self.assertRaisesRegex(ValueError, "Offline"):
                sources.cached(
                    MetricGrid.centered(self.center, (1.2, 0.6), 20), self.root, True
                )
            fetch.assert_called_once()

    def test_metric_cli_pack_and_bad_dimensions(self):
        from geobaker.sources import save_reference

        a = np.full((3, 40, 60), 50, dtype="float32")
        src = self.root / "src.tif"
        save_reference(src, self.grid, a, [])
        dst = self.root / "map.gbk"
        main(
            [
                "build",
                "--center",
                "121.47",
                "31.23",
                "--size-km",
                "1.2",
                "0.8",
                "--meters-per-pixel",
                "20",
                "--reference",
                str(src),
                "--offline",
                "--format",
                "pack",
                "-o",
                str(dst),
            ]
        )
        with MapReader(dst) as reader:
            self.assertEqual(reader.version, "GBK2")
            np.testing.assert_equal(reader.read(), a)
        bad = self.root / "wrong"
        with self.assertRaisesRegex(ValueError, "original"):
            compile_map(
                center=self.center,
                size_km=(1, 0.8),
                meters_per_pixel=20,
                reference=dst,
                output=bad,
            )
        self.assertFalse(bad.exists())
        damaged = bytearray(dst.read_bytes())
        damaged[-1] ^= 1
        dst.write_bytes(damaged)
        with (
            MapReader(dst) as reader,
            self.assertRaisesRegex(ValueError, "Corrupt block"),
        ):
            reader.read()

    def test_rectangular_blocks_and_sampling(self):
        for w, h in [(259, 131), (130, 257)]:
            g = MetricGrid.centered((151, -33), (w / 100, h / 100), 10)
            y, x = np.indices((h, w))
            a = np.array(
                [x + y / 10, np.where(x < 100, 80, 50), y * w + x], dtype="float32"
            )
            a[:, 0, 0] = np.nan
            f = self.root / f"{w}.gbk"
            write_pack(g, a, [], f, strategy="joint", max_error=1, target_ratio=1)
            with MapReader(f, cache_blocks=1) as reader:
                self.assertEqual(reader.version, "GBK2")
                self.assertEqual(reader.grid, g)
                np.testing.assert_equal(
                    reader.window(127, 127, 3, 3)[1:], a[1:, 127:130, 127:130]
                )
                np.testing.assert_equal(reader.read()[1:], a[1:])
                self.assertLessEqual(np.nanmax(np.abs(reader.read()[0] - a[0])), 1)
                for row, col in [(0, 0), (128, 128), (h - 1, w - 1)]:
                    lon, lat = transform(
                        g.crs,
                        "EPSG:4326",
                        [g.west + 10 * (col + 0.5)],
                        [g.north - 10 * (row + 0.5)],
                    )
                    sample = reader.sample(lon[0], lat[0])
                    self.assertEqual(
                        sample["density_per_km2"], row * w + col if row else None
                    )
                with self.assertRaises(ValueError):
                    reader.window(h - 1, w - 1, 2, 1)
                with self.assertRaises(ValueError):
                    reader.sample(151, 33)
                tif = f.with_suffix(".tif")
                reader.unpack(tif)
                np.testing.assert_equal(read_reference(tif, g)[0], reader.read())
            self.assertLessEqual(f.stat().st_size, w * h * 12)

    def test_local_reproject_verify_stats_rebuild(self):
        files = []
        for i, value in enumerate([40, 50, 200]):
            f = self.root / f"{i}.tif"
            with rasterio.open(
                f,
                "w",
                driver="GTiff",
                count=1,
                dtype="float32",
                height=64,
                width=64,
                crs="EPSG:4326",
                transform=rasterio.transform.from_bounds(
                    121.45, 31.21, 121.49, 31.25, 64, 64
                ),
            ) as ds:
                a = np.full((64, 64), value, dtype="float32")
                if i == 1:
                    a[:, 31:33] = 80
                ds.write(a, 1)
            files.append(str(f))
        args = [
            "build",
            "--center",
            "121.47",
            "31.23",
            "--size-km",
            "1.2",
            "0.8",
            "--meters-per-pixel",
            "20",
            "--offline",
            "--redistribute-pixels",
            "6",
        ]
        main(
            args
            + [
                "--dem",
                files[0],
                "--landcover",
                files[1],
                "--population",
                files[2],
                "-o",
                str(self.out),
            ]
        )
        verify(self.out)
        ref = self.out / "reference.tif"
        data, _ = read_reference(ref, self.grid)
        self.assertEqual(data.shape, (3, 40, 60))
        self.assertTrue(np.any(data[1] == 80))
        csv = self.root / "places.csv"
        csv.write_text("lon,lat\n121.47,31.23\n0,0\n")
        row = stats(self.out, facilities=csv)["regions"][0]
        self.assertEqual(row["facility_count"], 1)
        self.assertAlmostEqual(row["area_km2"], 0.96)
        self.assertAlmostEqual(row["game_land_population"], 192)
        copy = self.root / "copy"
        main(args + ["--reference", str(ref), "-o", str(copy)])
        for f in self.out.glob("*.png"):
            self.assertEqual(f.read_bytes(), (copy / f.name).read_bytes())
        packed = self.root / "metric.gbk"
        pack(self.out, packed)
        self.assertAlmostEqual(stats(packed)["regions"][0]["area_km2"], 0.96)
        restored = self.root / "restored"
        main(args + ["--reference", str(packed), "-o", str(restored)])
        verify(restored)
        try:
            import shapely
        except ImportError:
            return
        regions = self.root / "regions.json"
        regions.write_text(
            json.dumps(
                {
                    "type": "FeatureCollection",
                    "features": [
                        {
                            "type": "Feature",
                            "geometry": shapely.geometry.mapping(
                                shapely.box(121.45, 31.21, 121.49, 31.25)
                            ),
                        }
                    ],
                }
            )
        )
        self.assertEqual(stats(self.out, regions)["regions"][0]["pixels"], 2400)
