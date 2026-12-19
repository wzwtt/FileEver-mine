import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stdout
from unittest.mock import Mock, patch

import httpx

from fileever.anon import tag_sample
from fileever.browser import DirectLink
from fileever.cli import main
from fileever.config import Config
from fileever.cursor import unseal
from fileever.errors import Challenge, NotFound, Transient
from fileever.hosts.base import UploadResult
from fileever.http import read_range
from fileever.ledger import Ledger
from fileever.models import Copy, FileRecord, MISSING, OK, REPAIR_FAILED, UNKNOWN
from fileever.queue import due_keys
from fileever.service import FileEverService

LATER = "2999-01-01T00:00:00Z"
PAST = "2000-01-01T00:00:00Z"


class RecoveryTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.ledger = Ledger(tmp.name)
        self.browser = Mock()
        self.browser.mint.side_effect = self.mint
        self.fail = {}
        self.adapter = Mock()
        self.adapter.upload.return_value = UploadResult("new", "https://example.org/new", 4)
        self.enterContext(patch("fileever.service.get_adapter", return_value=self.adapter))
        self.service = self.enterContext(FileEverService(Config({}), self.ledger, browser=self.browser))
        self.service.client.close()
        self.service.client = httpx.Client(transport=httpx.MockTransport(self.read))
        self.seed = Copy("buzzheavier", "seed", status=OK, next_check=LATER)
        self.zero = Copy("zerofs", "zero", next_check=LATER)
        self.viking = Copy("vikingfile", "token", next_check=LATER)
        self.record = FileRecord("f_test", "private.bin", 4, sample_hash=tag_sample(b"data", b""),
                                 copies=[self.seed, self.zero, self.viking])

    def mint(self, host, file_id):
        if file_id in self.fail:
            raise self.fail[file_id]
        return DirectLink(host, file_id, "https://example.org/" + file_id)

    def read(self, req):
        start, end = map(int, req.headers["Range"][6:].split("-"))
        body = b"data"[start:end+1]
        return httpx.Response(206, content=body, headers={"Content-Range": f"bytes {start}-{end}/4"})

    def sync(self, host=None):
        self.ledger.save(self.record)
        self.service.sync([self.record.key], host)
        self.record = self.ledger.load(self.record.key)
        return self.record

    def test_unknown_is_not_a_repair_target(self):
        self.viking.next_refresh = PAST
        self.assertEqual(due_keys([self.record]), [])
        self.sync()
        self.browser.mint.assert_not_called()
        self.adapter.upload.assert_not_called()

    def test_legacy_missing_recovers_without_upload(self):
        raw = self.zero.to_dict()
        del raw["missing_hits"]
        raw.update(status=MISSING, next_check=PAST)
        self.record.upsert_copy(Copy.from_dict(raw))
        self.assertEqual(self.sync().copy_for("zerofs").status, OK)
        self.adapter.upload.assert_not_called()

    def test_two_404s_then_single_repair_and_deferred_verification(self):
        self.zero.next_check = PAST
        self.fail.update(zero=NotFound("404"), new=Challenge("token"))
        first = self.sync().copy_for("zerofs")
        self.assertEqual((first.status, first.missing_hits), (UNKNOWN, 1))
        self.adapter.upload.assert_not_called()
        first.next_check = PAST
        second = self.sync().copy_for("zerofs")
        self.assertEqual((second.id, second.status), ("new", UNKNOWN))
        self.assertIsNone(second.last_ok)
        self.assertEqual(due_keys([self.record]), [])
        self.sync()
        self.fail.clear()
        self.record.copy_for("zerofs").next_check = PAST
        self.assertEqual(self.sync().copy_for("zerofs").status, OK)
        self.adapter.upload.assert_called_once()

    def test_challenge_breaks_404_sequence(self):
        for exc, hits in [(NotFound(), 1), (Challenge(), 0), (NotFound(), 1)]:
            self.fail["zero"] = exc
            self.service.check_copy(self.record, self.zero)
            self.assertEqual((self.zero.status, self.zero.missing_hits), (UNKNOWN, hits))

    def test_probe_failure_cannot_fall_back_to_ledger_size(self):
        with patch("fileever.service.probe_range", side_effect=Transient("503")):
            self.assertEqual(self.service.check_copy(self.record, self.seed).status, UNKNOWN)

    def test_source_mismatch_prevents_copy(self):
        self.record.copies = [self.seed]
        self.record.sample_hash = "bad"
        self.assertEqual(self.sync().copies[0].status, REPAIR_FAILED)
        self.adapter.upload.assert_not_called()

    def test_target_mismatch_not_marked_ok_or_reuploaded(self):
        self.record.copies = [self.seed]
        with patch.object(self.service, "_sample_ok", side_effect=[True, False]):
            target = self.sync("zerofs").copy_for("zerofs")
        self.assertEqual(target.status, REPAIR_FAILED)
        self.assertIsNone(self.record.copy_for("vikingfile"))
        self.sync("zerofs")
        self.adapter.upload.assert_called_once()

    def test_refresh_keeps_old_id_until_verified(self):
        self.seed.next_refresh = PAST
        self.fail["new"] = Challenge()
        old = self.sync().copies[0]
        self.assertEqual((old.id, old.pending_id), ("seed", "new"))
        self.fail.clear()
        old.next_refresh = PAST
        self.assertEqual(self.sync().copies[0].id, "new")
        self.adapter.upload.assert_called_once()

    def test_health_exit_and_privacy(self):
        for count, code in [(1, 1), (3, 0), (0, 1)]:
            for index, copy in enumerate(self.record.copies):
                copy.status = OK if index < count else UNKNOWN
            self.ledger.save(self.record)
            with redirect_stdout(io.StringIO()) as out, patch.dict(os.environ, {"GITHUB_STEP_SUMMARY": ""}):
                self.assertEqual(main(["--data-dir", str(self.ledger.root), "status", "--health"]), code)
            self.assertIn("below quorum", out.getvalue())
            self.assertNotIn(self.record.name, out.getvalue())

    def test_secrets_never_written_as_plaintext(self):
        state = {"urls": ["secret-url"], "completion_token": "token-value"}
        self.zero.part_cursor = state
        for key in ("", "example-key"):
            with patch.dict(os.environ, {"FILEEVER_NAME_KEY": key}):
                path = self.ledger.save(self.record)
                self.assertNotIn("secret-url", path.read_text())
                saved = self.ledger.load(self.record.key).copy_for("zerofs")
                self.assertEqual(unseal(saved.part_cursor, self.record.key, "zerofs"), state if key else None)

    def test_invalid_partial_responses(self):
        for span, body in [("bytes 1-2/4", b"ab"), ("bytes 0-1/4", b"a"), ("bytes 0-1/4", b"abc")]:
            def handler(req):
                return httpx.Response(206, content=body, headers={"Content-Range": span})
            with httpx.Client(transport=httpx.MockTransport(handler)) as client, self.assertRaises(Transient):
                read_range(client, "https://example.org/file", 0, 1)


    def test_legacy_zerofs_recovery_through_batch_merge(self):
        from fileever.hosts.zerofs import ZeroFSAdapter
        received = []

        def transport(req):
            if req.method == "PUT":
                received.append(req.content)
                return httpx.Response(200)
            if "initiate" in req.url.path:
                return httpx.Response(200, json={"completion_token": "test", "upload_type": "single",
                                                 "url": "https://example.org/put"})
            return httpx.Response(200, json={"file_id": "restored"})

        self.fail["zero"] = NotFound("404")
        self.fail["token"] = Challenge()
        raw = self.record.to_dict()
        raw["copies"][1]["status"] = MISSING
        del raw["copies"][1]["missing_hits"]
        record = FileRecord.from_dict(raw)
        self.ledger.save(record)
        keys = due_keys(self.ledger.all(), host="zerofs")
        self.assertEqual(keys, [record.key])
        changes = self.ledger.root / "changes"
        self.service.changes_dir = changes
        with patch("fileever.service.get_adapter", return_value=ZeroFSAdapter(self.service.config)), patch(
            "fileever.hosts.zerofs.make_client", return_value=httpx.Client(transport=httpx.MockTransport(transport))
        ):
            self.service.sync(keys, host="zerofs")
        self.assertEqual(received, [b"data"])
        merged = Ledger(self.ledger.root / "final")
        merged.ensure()
        with redirect_stdout(io.StringIO()):
            self.assertEqual(main(["--data-dir", str(merged.root), "merge", "--changes-dir", str(changes)]), 0)
        restored = merged.load(record.key)
        self.assertEqual(restored.copy_for("zerofs").id, "restored")
        self.assertEqual(restored.copy_for("zerofs").status, OK)
        self.assertEqual(restored.copy_for("vikingfile").id, "token")
        self.assertEqual(json.loads(merged.manifest_path.read_text())["files"][0]["ok_count"], 2)
        self.assertEqual(due_keys([restored], host="zerofs"), [])
