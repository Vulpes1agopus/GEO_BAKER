import re
import threading
import unittest
import warnings
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch

import numpy as np
import rasterio
import requests

from geobaker.grid import Grid
from geobaker.http_range import PAGE_BYTES, RangeSource
from geobaker.sources import _read_segmented, remote_block


@contextmanager
def raster_server(data, *, mode="short"):
    ranges = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def do_HEAD(self):
            self.send_response(200)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()

        def do_GET(self):
            match = re.fullmatch(r"bytes=(\d+)-(\d+)", self.headers.get("Range", ""))
            if mode == "ignore" or match is None:
                self.send_response(200)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                return
            start, end = map(int, match.groups())
            end = min(end, len(data) - 1)
            ranges.append(start)
            content = data[start : end + 1]
            self.send_response(206)
            range_start = start + 1 if mode == "misplaced" else start
            self.send_header("Content-Range", f"bytes {range_start}-{end}/{len(data)}")
            self.send_header("Content-Length", str(len(content)))
            self.send_header(
                "ETag", '"other"' if mode == "replaced" and start else '"original"'
            )
            self.end_headers()
            try:
                self.wfile.write(content[:12288] if mode == "short" else content)
            except OSError:
                pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = threading.Thread(
            target=server.serve_forever, kwargs={"poll_interval": 0.02}
        )
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}/tile.tif", ranges
        finally:
            server.shutdown()
            thread.join()


class RasterTransferTests(unittest.TestCase):
    def test_short_http_reply_can_resume_and_decode(self):
        grid = Grid((0, 0, 1, 1), 256)
        values = (
            np.random.default_rng(10).uniform(10, 900, (256, 256)).astype("float32")
        )
        with rasterio.MemoryFile() as mem:
            with mem.open(
                driver="GTiff",
                width=256,
                height=256,
                count=1,
                dtype="float32",
                crs="EPSG:4326",
                transform=grid.transform,
                tiled=True,
            ) as ds:
                ds.write(values, 1)
            payload = mem.read()
        with (
            raster_server(payload) as (url, offsets),
            rasterio.Env(GDAL_DISABLE_READDIR_ON_OPEN="EMPTY_DIR"),
        ):
            np.testing.assert_equal(remote_block(url, grid, 0), values)
        self.assertIn(8192, offsets)
        # Exercise the adapter for installations without rasterio.open(opener=...).
        with (
            raster_server(payload) as (url, _),
            patch("geobaker.sources.SUPPORTS_OPENER", False),
            warnings.catch_warnings(),
        ):
            warnings.simplefilter("ignore", rasterio.errors.RasterioDeprecationWarning)
            np.testing.assert_equal(_read_segmented(url, grid, 0), values)

    def test_reject_bad_range_or_changed_source(self):
        cases = {
            "ignore": "Expected HTTP 206",
            "misplaced": "Unexpected Content-Range",
            "replaced": "changed during transfer",
        }
        for mode, message in cases.items():
            with (
                self.subTest(mode=mode),
                raster_server(b"x" * (PAGE_BYTES + 1), mode=mode) as (url, _),
                requests.Session() as session,
                RangeSource(session, url).open("tile.tif") as stream,
                self.assertRaisesRegex(OSError, message),
            ):
                stream.read()

    def test_start_at_nonzero_and_read_past_eof(self):
        payload = b"x" * PAGE_BYTES + b"abc"
        with (
            raster_server(payload) as (url, _),
            requests.Session() as session,
            RangeSource(session, url).open("tile.tif") as stream,
        ):
            stream.seek(PAGE_BYTES + 2)
            self.assertEqual(stream.read(16), b"c")
            self.assertEqual(stream.read(16), b"")
            stream.seek(-3, 2)
            self.assertEqual(stream.read(), b"abc")
