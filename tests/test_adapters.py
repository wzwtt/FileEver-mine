from __future__ import annotations

import json
import os
import tempfile
import unittest
import urllib.parse
from unittest import mock

import httpx

from fileever.config import Config
from fileever.errors import Challenge, SessionExpired, Transient, UploadError
from fileever.hosts.base import LocalSource, UploadResult, snapshot_state, valid_cursor
from fileever.hosts.buzzheavier import BuzzheavierAdapter
from fileever.hosts.vikingfile import VikingFileAdapter
from fileever.hosts.zerofs import ZeroFSAdapter

PART_SIZE = 1024 * 1024  # part_size_mb: 1


def make_config(data_dir: str) -> Config:
    return Config({
        "data_dir": data_dir,
        "part_size_mb": 1,
        "timeout": 5,
        "upload_workers": 1,
        "quorum": 3,
        "hosts": {
            "buzzheavier": {"enabled": True},
            "zerofs": {"enabled": True},
            "vikingfile": {"enabled": True},
        },
    })


def mocked_client(patch_target: str, handler):
    def factory(*_args, **_kwargs):
        return httpx.Client(transport=httpx.MockTransport(handler), timeout=5)

    return mock.patch(patch_target, factory)


class BaseAdapterTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = tmp.name
        # 1 MiB + 100 bytes -> exactly 2 parts at a 1 MiB part size.
        self.payload = os.urandom(PART_SIZE + 100)
        self.path = os.path.join(self.tmp, "test.bin")
        with open(self.path, "wb") as f:
            f.write(self.payload)
        self.source = LocalSource(self.path)


class CursorHelperTests(unittest.TestCase):
    def test_valid_cursor_accepts_match(self):
        cursor = {"v": 1, "part_size": PART_SIZE, "part_count": 2}
        self.assertEqual(valid_cursor(cursor, part_size=PART_SIZE, part_count=2), cursor)

    def test_valid_cursor_rejects_mismatch(self):
        base = {"v": 1, "part_size": PART_SIZE, "part_count": 2}
        self.assertIsNone(valid_cursor({**base, "v": 2}, part_size=PART_SIZE, part_count=2))
        self.assertIsNone(valid_cursor({**base, "part_size": 999}, part_size=PART_SIZE, part_count=2))
        self.assertIsNone(valid_cursor({**base, "part_count": 3}, part_size=PART_SIZE, part_count=2))
        self.assertIsNone(valid_cursor(None, part_size=PART_SIZE, part_count=2))
        self.assertIsNone(valid_cursor("junk", part_size=PART_SIZE, part_count=2))
        self.assertIsNone(valid_cursor(base, part_size=PART_SIZE, part_count=2, mode="multi"))

    def test_snapshot_state_is_deep_enough(self):
        state = {"done": [0], "etags": {"0": "e"}, "n": 5}
        snap = snapshot_state(state)
        state["done"].append(1)
        state["etags"]["1"] = "x"
        self.assertEqual(snap["done"], [0])
        self.assertEqual(snap["etags"], {"0": "e"})
        self.assertEqual(snap["n"], 5)


class BuzzheavierTests(BaseAdapterTest):
    def test_fresh_upload(self):
        parts: list[tuple[str, bytes]] = []
        init_calls = []

        def handler(request):
            url = str(request.url)
            if request.method == "POST" and url == "https://buzzheavier.com/api/upload":
                init_calls.append(1)
                return httpx.Response(200, json={"data": {"id": "up1", "location": "https://buzzheavier.com/sess/up1"}})
            if request.method == "PATCH":
                parts.append((request.headers["Upload-Part-Number"], request.content))
                return httpx.Response(204)
            if request.method == "POST" and url == "https://buzzheavier.com/api/upload/up1":
                return httpx.Response(200, json={"data": {"id": "final1"}})
            return httpx.Response(404, text=f"unexpected {request.method} {url}")

        adapter = BuzzheavierAdapter(make_config(self.tmp))
        with mocked_client("fileever.hosts.buzzheavier.make_client", handler):
            result = adapter.upload(self.source, "test.bin", len(self.payload))

        self.assertEqual(result.id, "final1")
        self.assertEqual(result.url, "https://buzzheavier.com/final1")
        self.assertEqual(result.size, len(self.payload))
        self.assertEqual(init_calls, [1])
        self.assertEqual([p[0] for p in parts], ["1", "2"])
        self.assertEqual(b"".join(p[1] for p in parts), self.payload)

    def test_resume_skips_completed_parts(self):
        parts: list[str] = []
        init_calls = []

        def handler(request):
            url = str(request.url)
            if request.method == "POST" and url == "https://buzzheavier.com/api/upload":
                init_calls.append(1)
                return httpx.Response(500)
            if request.method == "PATCH":
                parts.append(request.headers["Upload-Part-Number"])
                return httpx.Response(204)
            if request.method == "POST" and url == "https://buzzheavier.com/api/upload/up1":
                return httpx.Response(200, json={"data": {"id": "final1"}})
            return httpx.Response(404, text=f"unexpected {request.method} {url}")

        cursor = {
            "v": 1,
            "upload_id": "up1",
            "location": "https://buzzheavier.com/sess/up1",
            "part_size": PART_SIZE,
            "part_count": 2,
            "done": [0],
        }
        adapter = BuzzheavierAdapter(make_config(self.tmp))
        with mocked_client("fileever.hosts.buzzheavier.make_client", handler):
            result = adapter.upload(self.source, "test.bin", len(self.payload), cursor=cursor)

        self.assertEqual(result.id, "final1")
        self.assertEqual(init_calls, [])  # no new session
        self.assertEqual(parts, ["2"])  # only the missing part

    def test_progress_reports_done_parts(self):
        states: list[dict] = []

        def handler(request):
            url = str(request.url)
            if request.method == "POST" and url.endswith("/api/upload"):
                return httpx.Response(200, json={"data": {"id": "up1", "location": "https://buzzheavier.com/sess/up1"}})
            if request.method == "PATCH":
                return httpx.Response(204)
            if request.method == "POST":
                return httpx.Response(200, json={"data": {"id": "final1"}})
            return httpx.Response(404)

        adapter = BuzzheavierAdapter(make_config(self.tmp))
        with mocked_client("fileever.hosts.buzzheavier.make_client", handler):
            adapter.upload(self.source, "test.bin", len(self.payload), on_progress=states.append)

        self.assertEqual(states[-1]["done"], [0, 1])
        self.assertEqual(states[-1]["upload_id"], "up1")

    def test_progress_cb_sequence(self):
        events: list[tuple] = []

        def handler(request):
            url = str(request.url)
            if request.method == "POST" and url.endswith("/api/upload"):
                return httpx.Response(200, json={"data": {"id": "up1", "location": "https://buzzheavier.com/sess/up1"}})
            if request.method == "PATCH":
                return httpx.Response(204)
            if request.method == "POST":
                return httpx.Response(200, json={"data": {"id": "final1"}})
            return httpx.Response(404)

        adapter = BuzzheavierAdapter(make_config(self.tmp))
        with mocked_client("fileever.hosts.buzzheavier.make_client", handler):
            adapter.upload(
                self.source, "test.bin", len(self.payload),
                progress_cb=lambda p, d, t: events.append((p, d, t)),
            )

        self.assertEqual(events, [("start", 0, 2), ("part", 1, 2), ("part", 2, 2)])

    def test_progress_cb_resume_reports_done(self):
        events: list[tuple] = []
        cursor = {
            "v": 1,
            "upload_id": "up1",
            "location": "https://buzzheavier.com/sess/up1",
            "part_size": PART_SIZE,
            "part_count": 2,
            "done": [0],
        }

        def handler(request):
            if request.method == "PATCH":
                return httpx.Response(204)
            if request.method == "POST":
                return httpx.Response(200, json={"data": {"id": "final1"}})
            return httpx.Response(404)

        adapter = BuzzheavierAdapter(make_config(self.tmp))
        with mocked_client("fileever.hosts.buzzheavier.make_client", handler):
            adapter.upload(
                self.source, "test.bin", len(self.payload), cursor=cursor,
                progress_cb=lambda p, d, t: events.append((p, d, t)),
            )

        self.assertEqual(events, [("start", 1, 2), ("part", 2, 2)])

    def test_expired_session_raises(self):
        def handler(request):
            if request.method == "PATCH":
                return httpx.Response(410)
            if request.method == "POST" and str(request.url).endswith("/api/upload"):
                return httpx.Response(200, json={"data": {"id": "up1", "location": "https://buzzheavier.com/sess/up1"}})
            return httpx.Response(404)

        adapter = BuzzheavierAdapter(make_config(self.tmp))
        with mocked_client("fileever.hosts.buzzheavier.make_client", handler):
            with self.assertRaises(SessionExpired):
                adapter.upload(self.source, "test.bin", len(self.payload))

    def test_init_challenge(self):
        def handler(request):
            return httpx.Response(403, content=b"")

        adapter = BuzzheavierAdapter(make_config(self.tmp))
        with mocked_client("fileever.hosts.buzzheavier.make_client", handler):
            with self.assertRaises(Challenge):
                adapter.upload(self.source, "test.bin", len(self.payload))

    def test_short_read_raises(self):
        class TruncatedSource:
            size = len(self.payload)

            def read(self, start, length):
                return b"too-short"

        def handler(request):
            if request.method == "POST":
                return httpx.Response(200, json={"data": {"id": "up1", "location": "https://buzzheavier.com/sess"}})
            return httpx.Response(404)

        adapter = BuzzheavierAdapter(make_config(self.tmp))
        with mocked_client("fileever.hosts.buzzheavier.make_client", handler):
            with self.assertRaises(UploadError):
                adapter.upload(TruncatedSource(), "test.bin", len(self.payload))


class VikingFileTests(BaseAdapterTest):
    def test_complete_retries_only_metadata_and_exhausts(self):
        for statuses in ((500, 503, 200), (500, 500, 500)):
            requests = []
            base = self._handler({}, [])
            def handler(request):
                requests.append(request)
                if request.url.path == "/api/complete-upload":
                    return httpx.Response(statuses[len(requests)-4], json={"hash": "done"})
                return base(request)
            adapter = VikingFileAdapter(make_config(self.tmp))
            with mocked_client("fileever.hosts.vikingfile.make_client", handler), mock.patch("time.sleep"):
                if statuses[-1] == 200:
                    self.assertEqual(adapter.upload(self.source, "test.bin", len(self.payload)).id, "done")
                else:
                    with self.assertRaisesRegex(UploadError, "HTTP 500"):
                        adapter.upload(self.source, "test.bin", len(self.payload))
            self.assertEqual([r.method for r in requests], ["POST", "PUT", "PUT"] + ["POST"] * 3)
            self.assertEqual(len({r.content for r in requests[-3:]}), 1)


    @staticmethod
    def _handler(puts: dict, complete_requests: list[dict]):
        def handler(request):
            path = request.url.path
            if request.method == "POST" and path == "/api/get-upload-url":
                return httpx.Response(200, json={
                    "uploadId": "u1",
                    "key": "k1",
                    "urls": ["https://s3.test/p1", "https://s3.test/p2"],
                    "partSize": PART_SIZE,
                })
            if request.method == "PUT" and path in ("/p1", "/p2"):
                puts[path] = request.content
                return httpx.Response(200, headers={"ETag": f'"etag-{path[-1]}"'})
            if request.method == "POST" and path == "/api/complete-upload":
                complete_requests.append(urllib.parse.parse_qs(request.content.decode()))
                return httpx.Response(200, json={"hash": "vh1", "url": "https://vikingfile.com/f/vh1"})
            return httpx.Response(404, text=f"unexpected {request.method} {path}")

        return handler

    def test_fresh_upload(self):
        puts: dict = {}
        completes: list[dict] = []
        adapter = VikingFileAdapter(make_config(self.tmp))
        with mocked_client("fileever.hosts.vikingfile.make_client", self._handler(puts, completes)):
            result = adapter.upload(self.source, "test.bin", len(self.payload))

        self.assertEqual(result.id, "vh1")
        self.assertEqual(result.url, "https://vikingfile.com/f/vh1")
        self.assertEqual(sorted(puts), ["/p1", "/p2"])
        self.assertEqual(b"".join(puts[p] for p in sorted(puts)), self.payload)
        form = completes[0]
        self.assertEqual(form["uploadId"], ["u1"])
        self.assertEqual(form["key"], ["k1"])
        self.assertEqual(form["name"], ["test.bin"])
        self.assertEqual(form["parts[0][PartNumber]"], ["1"])
        self.assertEqual(form["parts[0][ETag]"], ["etag-1"])
        self.assertEqual(form["parts[1][ETag]"], ["etag-2"])

    def test_resume_skips_etagged_parts(self):
        puts: dict = {}
        completes: list[dict] = []
        cursor = {
            "v": 1,
            "upload_id": "u1",
            "key": "k1",
            "part_size": PART_SIZE,
            "urls": ["https://s3.test/p1", "https://s3.test/p2"],
            "etags": {"0": "etag-1"},
        }
        adapter = VikingFileAdapter(make_config(self.tmp))
        with mocked_client("fileever.hosts.vikingfile.make_client", self._handler(puts, completes)):
            result = adapter.upload(self.source, "test.bin", len(self.payload), cursor=cursor)

        self.assertEqual(result.id, "vh1")
        self.assertEqual(sorted(puts), ["/p2"])  # part 1 skipped
        form = completes[0]
        self.assertEqual(form["parts[0][ETag]"], ["etag-1"])
        self.assertEqual(form["parts[1][ETag]"], ["etag-2"])

    def test_expired_presigned_url(self):
        def handler(request):
            if request.method == "POST" and request.url.path == "/api/get-upload-url":
                return httpx.Response(200, json={
                    "uploadId": "u1", "key": "k1",
                    "urls": ["https://s3.test/p1", "https://s3.test/p2"],
                    "partSize": PART_SIZE,
                })
            if request.method == "PUT":
                return httpx.Response(403)
            return httpx.Response(404)

        adapter = VikingFileAdapter(make_config(self.tmp))
        with mocked_client("fileever.hosts.vikingfile.make_client", handler):
            with self.assertRaises(SessionExpired):
                adapter.upload(self.source, "test.bin", len(self.payload))

    def test_progress_reports_etags(self):
        states: list[dict] = []
        adapter = VikingFileAdapter(make_config(self.tmp))
        with mocked_client("fileever.hosts.vikingfile.make_client", self._handler({}, [])):
            adapter.upload(self.source, "test.bin", len(self.payload), on_progress=states.append)

        self.assertEqual(states[-1]["etags"], {"0": "etag-1", "1": "etag-2"})

    def test_transient_part_retries(self):
        attempts = {"n": 0}
        single_part = os.urandom(PART_SIZE)  # exactly one part for the single URL
        single_path = os.path.join(self.tmp, "one.bin")
        with open(single_path, "wb") as f:
            f.write(single_part)

        def handler(request):
            if request.method == "POST" and request.url.path == "/api/get-upload-url":
                return httpx.Response(200, json={
                    "uploadId": "u1", "key": "k1",
                    "urls": ["https://s3.test/p1"],
                    "partSize": PART_SIZE,
                })
            if request.method == "PUT":
                attempts["n"] += 1
                if attempts["n"] < 2:
                    return httpx.Response(503)
                return httpx.Response(200, headers={"ETag": '"e1"'})
            if request.method == "POST" and request.url.path == "/api/complete-upload":
                return httpx.Response(200, json={"hash": "vh1"})
            return httpx.Response(404)

        adapter = VikingFileAdapter(make_config(self.tmp))
        with mocked_client("fileever.hosts.vikingfile.make_client", handler):
            with mock.patch("fileever.hosts.vikingfile.time.sleep"):
                result = adapter.upload(LocalSource(single_path), "one.bin", len(single_part))
        self.assertEqual(result.id, "vh1")
        self.assertEqual(attempts["n"], 2)


class ZeroFSTests(BaseAdapterTest):
    def test_part_404_retries_only_affected_part(self):
        for mode, count in (("temporary", 2), ("persistent", 3), ("NoSuchUpload", 1)):
            puts = []
            def handler(request):
                if request.url.path == "/api/initiate-upload/":
                    self.assertEqual(json.loads(request.content)["bucket_code"], "e3")
                    return httpx.Response(200, json={"upload_type": "multi", "completion_token": "ct",
                        "part_urls": ["https://s3.test/a", "https://s3.test/b"]})
                if request.method == "PUT":
                    puts.append(request.url.path)
                    if puts[-1] == "/b" and (mode != "temporary" or len(puts) == 2):
                        return httpx.Response(404, text=mode)
                    return httpx.Response(200, headers={"ETag": "ok"})
                return httpx.Response(200, json={"file_id": "done"})
            adapter = ZeroFSAdapter(make_config(self.tmp))
            with mocked_client("fileever.hosts.zerofs.make_client", handler), mock.patch("time.sleep"):
                if mode == "temporary":
                    self.assertEqual(adapter.upload(self.source, "test.bin", len(self.payload)).id, "done")
                else:
                    with self.assertRaisesRegex(SessionExpired, "part 2 rejected"):
                        adapter.upload(self.source, "test.bin", len(self.payload))
            self.assertEqual(puts, ["/a"] + ["/b"] * count)


    def test_single_upload(self):
        puts: dict = {}
        completes: list[dict] = []

        def handler(request):
            path = request.url.path
            if request.method == "POST" and path == "/api/initiate-upload/":
                return httpx.Response(200, json={
                    "upload_type": "single",
                    "url": "https://s3.test/single",
                    "completion_token": "ct1",
                    "ssec_algorithm": "AES256",
                    "ssec_key": "k",
                    "ssec_key_md5": "m",
                })
            if request.method == "PUT" and path == "/single":
                puts["single"] = request.content
                self.assertIn("x-amz-server-side-encryption-customer-algorithm", request.headers)
                return httpx.Response(200)
            if request.method == "POST" and path == "/api/complete-single-upload/":
                completes.append(json.loads(request.content))
                return httpx.Response(200, json={"file_id": "z1"})
            return httpx.Response(404, text=f"unexpected {request.method} {path}")

        adapter = ZeroFSAdapter(make_config(self.tmp))
        with mocked_client("fileever.hosts.zerofs.make_client", handler):
            result = adapter.upload(self.source, "test.bin", len(self.payload))

        self.assertEqual(result.id, "z1")
        self.assertEqual(puts["single"], self.payload)
        self.assertEqual(completes[0], {"completion_token": "ct1"})

    def test_multipart_upload(self):
        puts: dict = {}
        completes: list[dict] = []

        def handler(request):
            path = request.url.path
            if request.method == "POST" and path == "/api/initiate-upload/":
                return httpx.Response(200, json={
                    "upload_type": "multi",
                    "completion_token": "ct2",
                    "part_urls": ["https://s3.test/m1", "https://s3.test/m2"],
                })
            if request.method == "PUT" and path in ("/m1", "/m2"):
                puts[path] = request.content
                return httpx.Response(200, headers={"ETag": f'"me-{path[-1]}"'})
            if request.method == "POST" and path == "/api/complete-multipart-upload/":
                completes.append(json.loads(request.content))
                return httpx.Response(200, json={"file_id": "z2"})
            return httpx.Response(404, text=f"unexpected {request.method} {path}")

        adapter = ZeroFSAdapter(make_config(self.tmp))
        with mocked_client("fileever.hosts.zerofs.make_client", handler):
            result = adapter.upload(self.source, "test.bin", len(self.payload))

        self.assertEqual(result.id, "z2")
        self.assertEqual(b"".join(puts[p] for p in sorted(puts)), self.payload)
        self.assertEqual(completes[0]["completion_token"], "ct2")
        self.assertEqual(completes[0]["parts"], [
            {"part_number": 1, "etag": "me-1"},
            {"part_number": 2, "etag": "me-2"},
        ])

    def test_multipart_resume_skips_etagged_parts(self):
        puts: dict = {}
        completes: list[dict] = []
        initiate_calls: list = []
        cursor = {
            "v": 1,
            "mode": "multi",
            "completion_token": "ct2",
            "ssec": {},
            "part_size": PART_SIZE,
            "part_count": 2,
            "part_urls": ["https://s3.test/m1", "https://s3.test/m2"],
            "etags": {"0": "me-1"},
        }

        def handler(request):
            path = request.url.path
            if request.method == "POST" and path == "/api/initiate-upload/":
                initiate_calls.append(1)
                return httpx.Response(500)
            if request.method == "PUT" and path in ("/m1", "/m2"):
                puts[path] = request.content
                return httpx.Response(200, headers={"ETag": f'"me-{path[-1]}"'})
            if request.method == "POST" and path == "/api/complete-multipart-upload/":
                completes.append(json.loads(request.content))
                return httpx.Response(200, json={"file_id": "z2"})
            return httpx.Response(404, text=f"unexpected {request.method} {path}")

        adapter = ZeroFSAdapter(make_config(self.tmp))
        with mocked_client("fileever.hosts.zerofs.make_client", handler):
            result = adapter.upload(self.source, "test.bin", len(self.payload), cursor=cursor)

        self.assertEqual(result.id, "z2")
        self.assertEqual(initiate_calls, [])  # reused session
        self.assertEqual(sorted(puts), ["/m2"])  # part 1 skipped
        self.assertEqual(completes[0]["parts"], [
            {"part_number": 1, "etag": "me-1"},
            {"part_number": 2, "etag": "me-2"},
        ])

    def test_single_resume_after_put(self):
        puts: dict = []
        completes: list[dict] = []
        cursor = {
            "v": 1,
            "mode": "single",
            "url": "https://s3.test/single",
            "completion_token": "ct1",
            "ssec": {},
            "put_done": True,
            "part_size": PART_SIZE,
            "part_count": 1,
        }

        def handler(request):
            path = request.url.path
            if request.method == "PUT":
                puts.append(1)
                return httpx.Response(200)
            if request.method == "POST" and path == "/api/complete-single-upload/":
                completes.append(json.loads(request.content))
                return httpx.Response(200, json={"file_id": "z1"})
            return httpx.Response(404, text=f"unexpected {request.method} {path}")

        adapter = ZeroFSAdapter(make_config(self.tmp))
        with mocked_client("fileever.hosts.zerofs.make_client", handler):
            result = adapter.upload(self.source, "test.bin", len(self.payload), cursor=cursor)

        self.assertEqual(result.id, "z1")
        self.assertEqual(puts, [])  # PUT already done before the crash
        self.assertEqual(completes[0], {"completion_token": "ct1"})

    def test_expired_presigned_part_url(self):
        def handler(request):
            if request.method == "POST" and request.url.path == "/api/initiate-upload/":
                return httpx.Response(200, json={
                    "upload_type": "multi",
                    "completion_token": "ct2",
                    "part_urls": ["https://s3.test/m1", "https://s3.test/m2"],
                })
            if request.method == "PUT":
                return httpx.Response(403)
            return httpx.Response(404)

        adapter = ZeroFSAdapter(make_config(self.tmp))
        with mocked_client("fileever.hosts.zerofs.make_client", handler):
            with self.assertRaises(SessionExpired):
                adapter.upload(self.source, "test.bin", len(self.payload))

    def test_progress_reports_etags(self):
        states: list[dict] = []

        def handler(request):
            path = request.url.path
            if request.method == "POST" and path == "/api/initiate-upload/":
                return httpx.Response(200, json={
                    "upload_type": "multi",
                    "completion_token": "ct2",
                    "part_urls": ["https://s3.test/m1", "https://s3.test/m2"],
                })
            if request.method == "PUT":
                return httpx.Response(200, headers={"ETag": '"me-1"'})
            if request.method == "POST":
                return httpx.Response(200, json={"file_id": "z2"})
            return httpx.Response(404)

        adapter = ZeroFSAdapter(make_config(self.tmp))
        with mocked_client("fileever.hosts.zerofs.make_client", handler):
            adapter.upload(self.source, "test.bin", len(self.payload), on_progress=states.append)

        self.assertEqual(states[-1]["etags"], {"0": "me-1", "1": "me-1"})

    def test_bad_part_size_cursor_discarded(self):
        initiate_calls: list = []
        cursor = {
            "v": 1,
            "mode": "multi",
            "completion_token": "ct2",
            "ssec": {},
            "part_size": PART_SIZE * 2,  # stale: config changed
            "part_count": 2,
            "part_urls": ["https://s3.test/m1", "https://s3.test/m2"],
            "etags": {"0": "old"},
        }

        def handler(request):
            path = request.url.path
            if request.method == "POST" and path == "/api/initiate-upload/":
                initiate_calls.append(1)
                return httpx.Response(200, json={
                    "upload_type": "multi",
                    "completion_token": "ct3",
                    "part_urls": ["https://s3.test/m1", "https://s3.test/m2"],
                })
            if request.method == "PUT":
                return httpx.Response(200, headers={"ETag": '"me-1"'})
            if request.method == "POST":
                return httpx.Response(200, json={"file_id": "z3"})
            return httpx.Response(404)

        adapter = ZeroFSAdapter(make_config(self.tmp))
        with mocked_client("fileever.hosts.zerofs.make_client", handler):
            result = adapter.upload(self.source, "test.bin", len(self.payload), cursor=cursor)

        self.assertEqual(result.id, "z3")
        self.assertEqual(initiate_calls, [1])  # stale cursor -> fresh session


class UploadResultTests(unittest.TestCase):
    def test_fields(self):
        result = UploadResult(id="a", url="u", size=1)
        self.assertEqual((result.id, result.url, result.size), ("a", "u", 1))


if __name__ == "__main__":
    unittest.main()
