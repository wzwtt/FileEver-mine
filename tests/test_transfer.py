import hashlib
import os
import tempfile
import unittest
from unittest.mock import patch

import httpx

from fileever.config import Config
from fileever.hosts.base import HttpSource
from fileever.hosts.buzzheavier import BuzzheavierAdapter
from fileever.ledger import Ledger
from fileever.models import Copy, FileRecord
from fileever.service import FileEverService
from fileever.errors import Challenge


class TransferTests(unittest.TestCase):
    @patch.dict(os.environ, {"FILEEVER_NAME_KEY": "offline-test-key"})
    def test_resume_across_process_boundaries(self):
        size = int(os.environ.get("FILEEVER_TEST_BYTES", 3 * 1024**2 + 123))
        config = Config({"replica_policy": "legacy", "upload_workers": 1, "part_size_mb": 1})
        accepted = []
        received = hashlib.sha256()
        expected = hashlib.sha256()
        interrupted = False
        sessions = []

        def read(req):
            start, end = map(int, req.headers["range"][6:].split("-"))
            part = start // config.part_size
            data = bytes([part % 251]) * (end - start + 1)
            return httpx.Response(206, content=data, headers={"Content-Range": f"bytes {start}-{end}/{size}"})

        def upload(req):
            nonlocal interrupted
            if req.method == "POST":
                if req.url.path.endswith("/upload"):
                    sessions.append(1)
                return httpx.Response(200, json={"data": {"id": "id", "location": "https://example.org/put"}})
            index = int(req.headers["Upload-Part-Number"])
            if index == 3 and not interrupted:
                interrupted = True
                return httpx.Response(429)
            accepted.append(index)
            received.update(req.content)
            return httpx.Response(204)

        def client(*args):
            return httpx.Client(transport=httpx.MockTransport(upload))

        with tempfile.TemporaryDirectory() as root, patch("fileever.hosts.buzzheavier.make_client", client):
            ledger = Ledger(root)
            ledger.ensure()
            record = FileRecord("f_transfer", "test", size, copies=[Copy("buzzheavier", "")])
            for attempt in range(2):
                with FileEverService(config, ledger) as service, httpx.Client(transport=httpx.MockTransport(read)) as src:
                    args = (record, record.copies[0], BuzzheavierAdapter(config), HttpSource(src, "https://example.org/f", size), size)
                    if not attempt:
                        with self.assertRaises(Challenge):
                            service._do_upload(*args)
                        record = Ledger(root).load(record.key)
                        self.assertIn("sealed", record.copies[0].part_cursor)
                    else:
                        result = service._do_upload(*args)
                        service._finish_upload(record, record.copies[0], result, verify=False)
            self.assertIsNone(ledger.load(record.key).copies[0].part_cursor)
        for i, start in enumerate(range(0, size, config.part_size)):
            expected.update(bytes([i % 251]) * min(config.part_size, size - start))
        self.assertEqual(accepted, list(range(1, i + 2)))
        self.assertEqual(len(sessions), 1)
        self.assertEqual(received.digest(), expected.digest())
