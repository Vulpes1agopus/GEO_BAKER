import json
import struct
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from geo_baker_pkg import core, io


def terrain(height):
    return core.wrap_terrain_tile(core.encode_leaf_node_qtr6(height, core.ZONE_NATURAL), "qtr6")


class PackRoundTripTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.tiles = self.root / "tiles"
        self.tiles.mkdir()
        self.pack = self.root / "terrain.dat"
        patcher = mock.patch.object(io, "TILE_DIR", self.tiles)
        patcher.start()
        self.addCleanup(patcher.stop)

    def write(self, name, data):
        (self.tiles / name).write_bytes(data)

    def test_incremental_preserves_pack_only_and_reuses_unchanged(self):
        self.write("1_1.qtree", terrain(-32))
        self.write("2_1.qtree", terrain(2))
        self.write("3_1.qtree", core.WATER_BYTE)
        io.pack_tiles(self.pack)
        (self.tiles / "1_1.qtree").unlink()
        self.write("2_1.qtree", terrain(44))
        self.write("4_1.qtree", terrain(13))
        compressor = mock.Mock(wraps=io._compressor())
        with mock.patch.object(io, "_compressor", return_value=compressor):
            io.incremental_pack(self.pack)
        self.assertEqual(compressor.compress.call_count, 2)
        with io.GeoPackReader(self.pack) as reader:
            self.assertEqual(reader.data_count, 4)
            self.assertEqual([reader.query_terrain(1.5, lo)["elevation"] for lo in (1, 2, 3, 4)],
                             [-32, 44, 0, 13])
            self.assertEqual(reader.raw_size, 3 * len(terrain(1)) + 1)

    def test_merge_transcodes_mixed_packs_and_first_wins(self):
        self.write("1_1.qtree", terrain(11))
        self.write("2_1.qtree", terrain(22))
        with mock.patch.object(io, "_compressor", return_value=None):
            io.pack_tiles(self.pack)
        (self.tiles / "1_1.qtree").unlink()
        self.write("2_1.qtree", terrain(99))
        self.write("3_1.qtree", terrain(33))
        other = self.root / "compressed.dat"
        io.pack_tiles(other)
        for first, second, overlap in [(self.pack, other, 22), (other, self.pack, 99)]:
            out = self.root / "merged.dat"
            io.merge_gpk(first, second, out)
            with io.GeoPackReader(out) as reader:
                self.assertEqual(reader.data_count, 3)
                self.assertEqual(reader.raw_size, 3 * len(terrain(1)))
                self.assertEqual([reader.query_terrain(1, x)["elevation"] for x in (1, 2, 3)],
                                 [11, overlap, 33])

    def test_rejects_truncated_index_offset_wrong_layer_and_bounds(self):
        self.write("-180_1.qtree", terrain(8))
        self.write("180_0.qtree", terrain(55))
        io.pack_tiles(self.pack)
        with io.GeoPackReader(self.pack) as reader:
            self.assertEqual(reader.data_count, 1)
            for lat, lon in [(0, 180), (-91, 0), (90, 0), (0, -181)]:
                with self.assertRaises(ValueError):
                    reader.query_terrain(lat, lon)
            with self.assertRaises(ValueError):
                reader.query_population(1, -180)
        blob = bytearray(self.pack.read_bytes())
        struct.pack_into("<QQ", blob, core._GPK_HEADER_SIZE, len(blob), 10)
        self.pack.write_bytes(blob)
        with io.GeoPackReader(self.pack) as reader, self.assertRaises(ValueError):
            reader.query_terrain(-90, -180)
        self.pack.write_bytes(blob[:-10])
        with self.assertRaises(ValueError):
            io.GeoPackReader(self.pack)

    def test_bad_input_preserves_pack_and_cleans_temp_file(self):
        self.write("0_0.qtree", terrain(3))
        io.pack_tiles(self.pack)
        before = self.pack.read_bytes()
        self.write("0_0.qtree", b"")
        with self.assertRaises(ValueError):
            io.incremental_pack(self.pack)
        self.assertEqual(self.pack.read_bytes(), before)
        self.assertFalse(list(self.root.glob("*.tmp")))
        self.assertIsNone(io.query_elevation(0, 0))

    def test_population_and_legacy_tiles(self):
        header = struct.pack("<4sHIIH", b"QTR5", 5, 1, 2, 0)
        self.write("1_-2.pop", header + core.encode_pop_leaf_node(120, 1))
        self.write("1_-2.qtree", core.encode_leaf_node_16(305, 1))
        self.write("0_0.pop", core.WATER_BYTE)
        io.pack_population(self.pack)
        for lat, lon in [(0.0, 0.0), (-1.6, 1.25)]:
            self.assertEqual(io.query_population(lat, lon), io.query_population_pack(lat, lon, self.pack))
        before = self.pack.read_bytes()
        with self.assertRaises(ValueError):
            io.incremental_pack(self.pack)
        self.assertEqual(before, self.pack.read_bytes())

    def test_zstd_required_for_compressed_input(self):
        self.write("0_0.qtree", core.WATER_BYTE)
        io.pack_tiles(self.pack)
        with mock.patch.dict(sys.modules, {"zstandard": None}), self.assertRaises(RuntimeError):
            io.GeoPackReader(self.pack)

    def test_shard_compression_uses_flag_even_when_compressed_larger(self):
        self.write("179_89.qtree", core.WATER_BYTE)
        out = self.root / "shards"
        io.pack_shards(out, 11, include_population=False)
        manifest = json.loads((out / "manifest.json").read_text())
        entry, = manifest["shards"]
        self.assertGreater(entry["data_bytes"], entry["raw_bytes"])
        self.assertEqual(manifest["compression"], "zstd-per-tile")
        header = io._SHARD_HEADER.unpack_from((out / entry["path"]).read_bytes())
        self.assertEqual(header[-1], 1)
        self.assertEqual((entry["tile_w"], entry["tile_h"]), (8, 4))

    def test_full_verification_rejects_damage_in_unsampled_quadrant(self):
        leaf = core.encode_leaf_node_16(10, 1)
        branch = core.encode_branch_node_16
        self.assertTrue(core.verify_tile(leaf, core.decode_node_16))
        for invalid in (leaf + b"!", leaf * 5, branch(9) + leaf * 3 + branch(1) + leaf * 4,
                        branch(9) + leaf * 3 + branch(5) + leaf * 3):
            self.assertFalse(core.verify_tile(invalid, core.decode_node_16))
        self.assertTrue(core.verify_tile(branch(9) + leaf * 3 + branch(5) + leaf * 4, core.decode_node_16))
