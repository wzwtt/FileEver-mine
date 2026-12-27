"""End-to-end peer loss drill with local HTTP transports and production adapters."""
import hashlib
import os
import tempfile
import unittest
from contextlib import ExitStack
from itertools import combinations
from unittest.mock import Mock, patch

import httpx

from fileever.util import sample_hash
from fileever.browser import DirectLink
from fileever.config import Config
from fileever.ledger import Ledger
from fileever.models import Copy, FileRecord, LOST, OK
from fileever.service import FileEverService
from fileever.util import chunk_ranges


class PeerDrill(unittest.TestCase):
    def test_peer_loss_and_keepalive(self):
        size = int(os.environ.get("FILEEVER_TEST_BYTES", 2**21 + 123))
        config = Config({"replica_policy": {"zerofs": "read_write", "vikingfile": "read_write"}, "part_size_mb": 8 if size > 2**24 else 1, "upload_workers": 2})
        ranges = chunk_ranges(size, config.part_size)
        hosts = config.enabled_hosts()

        def data(start, length):
            # Each part carries a distinct pattern, including the short tail.
            return bytes([(start // config.part_size) % 251]) * length

        def digest(body):
            return hashlib.sha256(body).digest()

        expected = {i: digest(data(*span)) for i, span in enumerate(ranges)}
        sample = sample_hash(data(0, 65536), data(size-65536, 65536))

        def handler(req):
            host = req.url.host.split(".")[0]
            if req.method == "GET":
                start, end = map(int, req.headers["Range"][6:].split("-"))
                if req.url.path.startswith("/old") and host in failed:
                    return httpx.Response(404)
                if req.url.path.startswith("/new"):
                    self.assertIn((host, req.url.path[1:]), verified)
                reads.add(host)
                return httpx.Response(206, content=data(start, end-start+1),
                                      headers={"Content-Range": f"bytes {start}-{end}/{size}"})
            if req.method in ("PUT", "PATCH"):
                i = int(req.headers["Upload-Part-Number"])-1 if req.method == "PATCH" else int(req.url.path[1:])
                self.assertNotIn(i, received[host])
                received[host][i] = digest(req.content)
                return httpx.Response(200, headers={"etag": f"etag-{i}"})
            if req.url.path in ("/api/upload", "/api/get-upload-url", "/api/initiate-upload/"):
                received[host] = {}
            urls = [f"https://{host}.example/{i}" for i in expected]
            if req.url.path == "/api/upload":
                return httpx.Response(200, json={"data": {"id": "session", "location": urls[0]}})
            if req.url.path == "/api/get-upload-url":
                return httpx.Response(200, json={"uploadId": "session", "key": "test", "urls": urls,
                                                 "partSize": config.part_size})
            if req.url.path == "/api/initiate-upload/":
                return httpx.Response(200, json={"completion_token": "test", "part_urls": urls})
            self.assertEqual(received[host], expected)
            completed[host] += 1
            fid = "new" + str(completed[host])
            verified.add((host, fid))
            return httpx.Response(200, json={"hash": fid, "file_id": fid, "data": {"id": fid}})

        def client(*args, **kwargs):
            return httpx.Client(transport=httpx.MockTransport(handler))

        browser = Mock()
        browser.mint.side_effect = lambda h, i: DirectLink(h, i, f"https://{h}.example/{i}")
        with ExitStack() as stack:
            for h in hosts:
                stack.enter_context(patch(f"fileever.hosts.{h}.make_client", client))
            stack.enter_context(patch("fileever.service.make_client", client))
            for n in range(4):
                for failed in combinations(hosts, n):
                    with self.subTest(failed=failed), tempfile.TemporaryDirectory() as root:
                        verified = set()
                        reads = set()
                        completed = dict.fromkeys(hosts, 0)
                        received = {h: {} for h in hosts}
                        ledger = Ledger(root)
                        ledger.ensure()
                        record = FileRecord("f_drill", "test", size, sample_hash=sample,
                                            policy=config.policy, copies=[Copy(h, f"old{i}", slot=i, status=OK) for h in hosts for i in (1, 2)])
                        ledger.save(record)
                        with FileEverService(config, ledger, browser=browser) as service:
                            service.sync([record.key])
                        record = ledger.load(record.key)
                        self.assertEqual(reads, set(hosts) if n < 3 else set())
                        if n == 3:
                            self.assertTrue(all(c.status == LOST for c in record.copies))
                            self.assertFalse(any(received.values()))
                        else:
                            self.assertEqual(record.ok_count, 6)
                            for h in hosts:
                                self.assertEqual(received[h], expected if h in failed else {})
                                self.assertEqual(completed[h], 2 if h in failed else 0)
                                for i in (1, 2):
                                    self.assertEqual(record.copy_for(h, i).id, ("new" if h in failed else "old") + str(i))
