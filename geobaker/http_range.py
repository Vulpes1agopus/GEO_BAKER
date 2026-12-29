"""Bounded read-through HTTP Range access for recovering interrupted TIFF reads."""

import io
import re
from collections import OrderedDict

import requests

PAGE_BYTES = 128 * 1024
READ_BYTES = 8 * 1024
CACHE_PAGES = 32
CONTENT_RANGE = re.compile(r"bytes (\d+)-(\d+)/(\d+)")


class RangeSource:
    def __init__(self, session, url):
        self.session = session
        self.url = url
        self.size = None
        self.validator = None
        self.pages = OrderedDict()
        self.error = None

    def open(self, path, mode="rb"):
        if path != "tile.tif" or mode not in ("r", "rb"):
            raise FileNotFoundError(path)
        return RangeFile(self)

    def _page(self, start):
        if self.error is not None:
            raise self.error
        if start not in self.pages:
            try:
                self.pages[start] = self._fetch_page(start)
            except OSError as exc:
                self.error = exc
                raise
            if len(self.pages) > CACHE_PAGES:
                self.pages.popitem(last=False)
        self.pages.move_to_end(start)
        return self.pages[start]

    def _response_range(self, response, start, requested_end):
        if response.status_code != 206:
            raise OSError(f"Expected HTTP 206, received {response.status_code}")
        match = CONTENT_RANGE.fullmatch(response.headers.get("Content-Range", ""))
        if not match:
            raise OSError("Missing or invalid Content-Range")
        first, last, size = map(int, match.groups())
        if first != start or not first <= last <= requested_end or last >= size:
            raise OSError("Unexpected Content-Range")
        if response.headers.get("Content-Encoding", "identity").lower() != "identity":
            raise OSError("Expected an unencoded HTTP range response")

        etag = response.headers.get("ETag")
        if etag and not etag.startswith("W/"):
            validator = ("ETag", etag, "If-Match")
        else:
            modified = response.headers.get("Last-Modified")
            validator = (
                ("Last-Modified", modified, "If-Unmodified-Since") if modified else None
            )
        if self.size is None:
            self.size = size
            self.validator = validator
        elif size != self.size or self.validator != validator:
            raise OSError("Remote TIFF changed during transfer")
        return last

    def _fetch_page(self, start):
        end = start + PAGE_BYTES - 1
        data = bytearray()
        stalls = 0
        while True:
            if self.size is not None:
                end = min(end, self.size - 1)
            first = start + len(data)
            if first > end:
                return bytes(data)
            if self.size is not None and self.validator is None:
                raise OSError("Remote TIFF has no version validator for range requests")
            headers = {"Range": f"bytes={first}-{end}", "Accept-Encoding": "identity"}
            if self.validator is not None:
                _, value, condition = self.validator
                headers[condition] = value
            try:
                with self.session.get(
                    self.url, headers=headers, stream=True, timeout=(10, 25)
                ) as response:
                    if response.status_code in (429, 500, 502, 503, 504):
                        response.raise_for_status()
                    last = self._response_range(response, first, end)
                    for part in response.iter_content(READ_BYTES):
                        if start + len(data) + len(part) > last + 1:
                            raise OSError("Response exceeded the advertised byte range")
                        data.extend(part)
            except requests.RequestException as exc:
                if start + len(data) == first:
                    stalls += 1
                    if stalls >= 3:
                        raise OSError(
                            f"Range transfer stalled at byte {first}"
                        ) from exc
                    continue
            if start + len(data) == first:
                stalls += 1
                if stalls >= 3:
                    raise OSError(f"Empty range response at byte {first}")
            else:
                stalls = 0


class RangeFile(io.RawIOBase):
    def __init__(self, source):
        super().__init__()
        self.source = source
        # Rasterio 1.3's FilePath clones file handles via the filesystem opener.
        self.fs = source
        self.path = "tile.tif"
        self.mode = "rb"
        self.position = 0

    def readable(self):
        return True

    def seekable(self):
        return True

    def tell(self):
        return self.position

    def seek(self, offset, whence=io.SEEK_SET):
        if whence == io.SEEK_CUR:
            offset += self.position
        elif whence == io.SEEK_END:
            if self.source.size is None:
                self.source._page(0)
            offset += self.source.size
        elif whence != io.SEEK_SET:
            raise ValueError("Invalid seek origin")
        if offset < 0:
            raise OSError("Negative seek offset")
        self.position = offset
        return offset

    def readinto(self, buffer):
        view = memoryview(buffer).cast("B")
        written = 0
        while written < len(view) and (
            self.source.size is None or self.position < self.source.size
        ):
            start = self.position // PAGE_BYTES * PAGE_BYTES
            data = self.source._page(start)
            offset = self.position - start
            count = min(len(view) - written, len(data) - offset)
            if count <= 0:
                break
            view[written : written + count] = data[offset : offset + count]
            self.position += count
            written += count
        return written
