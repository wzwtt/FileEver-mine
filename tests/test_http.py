from __future__ import annotations

import unittest
from unittest import mock

import httpx

from fileever.errors import Challenge, NotFound, RangeNotSupported, RateLimited, Transient
from fileever.http import probe_range, read_range, read_range_retry, sample_from_http
from fileever.util import sample_hash


def make_client(handler):
    return httpx.Client(transport=httpx.MockTransport(handler), timeout=5)


class ReadRangeTests(unittest.TestCase):
    def test_206_returns_requested_bytes(self):
        seen = {}

        def handler(request):
            seen["range"] = request.headers.get("Range")
            return httpx.Response(206, content=b"0123456789", headers={"Content-Range": "bytes 10-19/100"})

        with make_client(handler) as client:
            self.assertEqual(read_range(client, "https://x/file", 10, 19), b"0123456789")
        self.assertEqual(seen["range"], "bytes=10-19")

    def test_200_with_offset_raises_range_not_supported(self):
        def handler(request):
            return httpx.Response(200, content=b"full-body-should-not-be-buffered")

        with make_client(handler) as client:
            with self.assertRaises(RangeNotSupported):
                read_range(client, "https://x/file", 10, 19)

    def test_200_first_byte_only(self):
        def handler(request):
            return httpx.Response(200, content=b"abcdef")

        with make_client(handler) as client:
            self.assertEqual(read_range(client, "https://x/file", 0, 0), b"a")

    def test_status_mapping(self):
        cases = {404: NotFound, 410: NotFound, 429: RateLimited, 403: Challenge, 503: Transient}
        for status, exc in cases.items():
            def handler(request, status=status):
                return httpx.Response(status, content=b"")

            with make_client(handler) as client:
                with self.assertRaises(exc):
                    read_range(client, "https://x/file", 0, 9)


class ProbeRangeTests(unittest.TestCase):
    def test_content_range_total(self):
        def handler(request):
            self.assertEqual(request.headers.get("Range"), "bytes=0-0")
            return httpx.Response(206, content=b"x", headers={"Content-Range": "bytes 0-0/12345"})

        with make_client(handler) as client:
            self.assertEqual(probe_range(client, "https://x/f", {}), 12345)

    def test_200_falls_back_to_content_length(self):
        def handler(request):
            return httpx.Response(200, content=b"only-first-byte-is-read-here!")

        with make_client(handler) as client:
            self.assertEqual(probe_range(client, "https://x/f", {}), 29)

    def test_error_statuses(self):
        for status, exc in ((404, NotFound), (403, Challenge), (429, RateLimited), (502, Transient)):
            def handler(request, status=status):
                return httpx.Response(status, content=b"")

            with make_client(handler) as client:
                with self.assertRaises(exc):
                    probe_range(client, "https://x/f", {})


class RetryTests(unittest.TestCase):
    def test_transient_then_success(self):
        calls = {"n": 0}

        def handler(request):
            calls["n"] += 1
            if calls["n"] == 1:
                return httpx.Response(503, content=b"")
            return httpx.Response(206, content=b"ok", headers={"Content-Range": "bytes 0-1/2"})

        with make_client(handler) as client:
            with mock.patch("fileever.http.backoff", return_value=0.0):
                self.assertEqual(read_range_retry(client, "https://x/f", 0, 1), b"ok")
        self.assertEqual(calls["n"], 2)

    def test_exhausted_retries_raise(self):
        def handler(request):
            return httpx.Response(503, content=b"")

        with make_client(handler) as client:
            with mock.patch("fileever.http.backoff", return_value=0.0):
                with self.assertRaises(Transient):
                    read_range_retry(client, "https://x/f", 0, 1, attempts=2)


class SampleFromHttpTests(unittest.TestCase):
    def test_first_and_last_windows(self):
        data = bytes(range(256)) * 4  # 1024 bytes

        def handler(request):
            spec = request.headers["Range"].removeprefix("bytes=")
            start, end = (int(x) for x in spec.split("-"))
            return httpx.Response(
                206,
                content=data[start:end + 1],
                headers={"Content-Range": f"bytes {start}-{end}/{len(data)}"},
            )

        with make_client(handler) as client:
            digest = sample_from_http(client, "https://x/f", len(data), {}, window=64)
        self.assertEqual(digest, sample_hash(data[:64], data[-64:]))

    def test_small_file_single_window(self):
        data = b"tiny"

        def handler(request):
            return httpx.Response(206, content=data, headers={"Content-Range": f"bytes 0-3/{len(data)}"})

        with make_client(handler) as client:
            digest = sample_from_http(client, "https://x/f", len(data), {}, window=64)
        self.assertEqual(digest, sample_hash(data, b""))


if __name__ == "__main__":
    unittest.main()
