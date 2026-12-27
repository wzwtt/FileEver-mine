import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stdout
from unittest.mock import Mock, patch

import httpx

from fileever.util import sample_hash
from fileever.browser import DirectLink
from fileever.cli import main
from fileever.config import Config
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
        config = self.ledger.root / "readable.yml"
        config.write_text("replica_policy: {zerofs: read_write, vikingfile: read_write}")
        self.enterContext(patch.dict(os.environ, {"FILEEVER_CONFIG": str(config)}))
        self.browser = Mock()
        self.browser.mint.side_effect = self.mint
        self.errors_by_id = {}
        self.adapter = Mock()
        self.adapter.upload.return_value = UploadResult("new", "https://example.org/new", 4)
        self.enterContext(patch("fileever.service.get_adapter", return_value=self.adapter))
        self.service = self.enterContext(FileEverService(Config({"replica_policy": {"zerofs": "read_write", "vikingfile": "read_write"}}), self.ledger, browser=self.browser))
        self.service.client.close()
        self.service.client = httpx.Client(transport=httpx.MockTransport(self.read))
        self.seed = Copy("buzzheavier", "seed", status=OK, next_check=LATER)
        self.zero = Copy("zerofs", "zero", next_check=LATER)
        self.viking = Copy("vikingfile", "token", next_check=LATER)
        self.record = FileRecord("f_test", "private.bin", 4, sample_hash=sample_hash(b"data", b""),
                                 policy=self.service.config.policy,
                                 copies=[self.seed, self.zero, self.viking] + [
                                     Copy(h, h + "-pending", slot=2, next_check=LATER)
                                     for h in self.service.config.enabled_hosts()])

    def mint(self, host, file_id):
        if file_id in self.errors_by_id:
            raise self.errors_by_id[file_id]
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

    def test_one_404_then_single_repair_and_deferred_verification(self):
        self.zero.next_check = PAST
        self.errors_by_id.update(zero=NotFound("404"), new=Challenge("token"))
        repaired = self.sync().copy_for("zerofs")
        self.assertEqual((repaired.id, repaired.status), ("new", UNKNOWN))
        self.assertIsNone(repaired.last_ok)
        self.assertEqual(due_keys([self.record]), [])
        self.sync()
        self.errors_by_id.clear()
        self.record.copy_for("zerofs").next_check = PAST
        self.assertEqual(self.sync().copy_for("zerofs").status, OK)
        self.adapter.upload.assert_called_once()

    def test_challenge_breaks_410_sequence(self):
        for exc, hits in [(NotFound(status_code=410), 1), (Challenge(), 0), (NotFound(status_code=410), 1)]:
            self.errors_by_id["zero"] = exc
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
        self.record.copies = [self.seed, self.record.copy_for("zerofs", 2)]
        with patch.object(self.service, "_sample_ok", side_effect=[True, False]):
            target = self.sync("zerofs").copy_for("zerofs")
        self.assertEqual(target.status, REPAIR_FAILED)
        self.assertIsNone(self.record.copy_for("vikingfile"))
        self.sync("zerofs")
        self.adapter.upload.assert_called_once()

    def test_refresh_keeps_old_id_until_verified(self):
        self.seed.pending_id = "new"
        self.seed.next_refresh = PAST
        self.errors_by_id["new"] = Challenge()
        old = self.sync().copies[0]
        self.assertEqual((old.id, old.pending_id), ("seed", "new"))
        self.errors_by_id.clear()
        old.next_refresh = PAST
        self.assertEqual(self.sync().copies[0].id, "new")
        self.adapter.upload.assert_not_called()

    def test_health_exit_and_privacy(self):
        for count, code in [(1, 1), (6, 0), (0, 1)]:
            for index, copy in enumerate(self.record.copies):
                copy.status = OK if index < count else UNKNOWN
            self.ledger.save(self.record)
            with redirect_stdout(io.StringIO()) as out, patch.dict(os.environ, {"GITHUB_STEP_SUMMARY": ""}):
                self.assertEqual(main(["--data-dir", str(self.ledger.root), "status", "--health"]), code)
            self.assertIn("below quorum", out.getvalue())
            self.assertNotIn(self.record.name, out.getvalue())

    def test_secrets_never_written_as_plaintext(self):
        state = {"urls": ["secret-url"], "completion_token": "token-value"}
        changes = self.ledger.root / "changes"
        self.service.changes_dir = changes
        self.service._save_part_cursor(self.record, self.zero, state)
        for path in self.ledger.root.rglob("*.json"):
            self.assertNotIn("secret-url", path.read_text())
            self.assertNotIn("part_cursor", path.read_text())
        self.assertEqual(self.ledger.load(self.record.key).copy_for("zerofs").part_cursor, state)
        self.service._save_part_cursor(self.record, self.zero, None)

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

        self.errors_by_id["zero"] = NotFound("404")
        self.errors_by_id["token"] = Challenge()
        raw = self.record.to_dict()
        raw["copies"][1]["status"] = MISSING
        del raw["copies"][1]["missing_hits"]
        record = FileRecord.from_dict(raw)
        self.ledger.save(record)
        original = self.ledger.path_for(record.key).read_bytes()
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
        merged.path_for(record.key).parent.mkdir(parents=True, exist_ok=True)
        merged.path_for(record.key).write_bytes(original)
        with redirect_stdout(io.StringIO()):
            self.assertEqual(main(["--data-dir", str(merged.root), "merge", "--changes-dir", str(changes)]), 0)
        restored = merged.load(record.key)
        self.assertEqual(restored.copy_for("zerofs").id, "restored")
        self.assertEqual(restored.copy_for("zerofs").status, OK)
        self.assertEqual(restored.copy_for("vikingfile").id, "token")
        self.assertEqual(json.loads(merged.manifest_path.read_text())["files"][0]["ok_count"], 2)
        self.assertEqual(due_keys([restored], host="zerofs"), [])

    def test_all_eight_failure_combinations(self):
        from itertools import combinations
        from fileever.models import LOST
        hosts = ("buzzheavier", "zerofs", "vikingfile")
        for count in range(4):
            for failed in combinations(hosts, count):
                with self.subTest(failed=failed):
                    self.service._link_cache.clear()
                    self.record.copies = [Copy(h, h + str(i), slot=i, status=OK, next_check=PAST)
                                          for h in hosts for i in (1, 2)]
                    self.errors_by_id = {c.id: NotFound("404") for c in self.record.copies if c.host in failed}
                    transfers = []

                    def upload(source, name, size, **kwargs):
                        transfers.append((source.url, source.read(0, size)))
                        return UploadResult(f"restored{len(transfers)}", "https://example.org/restored", size)

                    self.adapter.upload.side_effect = upload
                    second = self.sync()
                    if count == 3:
                        self.assertTrue(all(c.status == LOST for c in second.copies))
                        self.assertEqual(transfers, [])
                    else:
                        self.assertEqual(second.ok_count, 6)
                        self.assertEqual(len(transfers), 2 * count)
                        for url, body in transfers:
                            self.assertNotIn(url.split("/")[-1], self.errors_by_id)
                            self.assertEqual(body, b"data")
                        for h in failed:
                            self.assertTrue(second.copy_for(h).id.startswith("restored"))
                    self.assertEqual(due_keys([second]), [])

    def test_last_source_blocked_then_recovers(self):
        from fileever.util import parse_iso, utcnow
        self.seed.next_check = PAST
        self.zero.status = MISSING
        self.zero.next_check = PAST
        self.errors_by_id = {c.id: Challenge() for c in self.record.copies if c.slot == 2}
        self.errors_by_id.update({"seed": NotFound(), "token": Challenge()})
        self.adapter.exists.return_value = {"exist": True, "hash": "token", "size": 4}
        blocked = self.sync()
        last = blocked.copy_for("vikingfile")
        self.assertEqual(blocked.ok_count, 0)
        self.assertEqual(last.status, UNKNOWN)
        self.assertIn("confirms presence", last.error)
        self.assertLessEqual((parse_iso(last.next_check)-utcnow()).total_seconds(), 21600)
        self.assertEqual(due_keys([blocked]), [])
        self.adapter.upload.assert_not_called()
        self.errors_by_id.pop("token")
        last.next_check = PAST
        blocked.copy_for("buzzheavier").next_check = PAST
        recovered = self.sync()
        self.assertEqual(recovered.ok_count, 3)
        self.assertEqual(self.adapter.upload.call_count, 2)
        self.assertEqual(recovered.copy_for("vikingfile").id, "token")

    def test_scheduled_keepalive_checks_all_hosts_without_upload(self):
        requests = []
        def handler(req):
            requests.append((req.method, req.headers["Range"]))
            return self.read(req)
        self.service.client.close()
        self.service.client = httpx.Client(transport=httpx.MockTransport(handler))
        for c in self.record.copies:
            c.status = OK
            c.next_check = PAST
            c.next_refresh = LATER
        ids = [c.id for c in self.record.copies]
        self.assertEqual(due_keys([self.record]), [self.record.key])
        checked = self.sync()
        self.assertEqual([c.id for c in checked.copies], ids)
        self.assertTrue(all(c.last_ok and c.next_refresh is None for c in checked.copies))
        self.assertEqual(requests, [("GET", "bytes=0-0"), ("GET", "bytes=0-3")]*6)
        self.assertEqual(due_keys([checked]), [])
        self.adapter.upload.assert_not_called()

    def test_verify_only_never_repairs_or_refreshes(self):
        self.seed.next_refresh = PAST
        self.zero.status = MISSING
        self.errors_by_id["token"] = Challenge()
        self.ledger.save(self.record)
        self.service.sync([self.record.key], verify_only=True)
        result = self.ledger.load(self.record.key)
        self.assertEqual(result.copy_for("zerofs").status, MISSING)
        self.assertEqual(result.copy_for("vikingfile").status, UNKNOWN)
        self.assertIsNone(result.copy_for("buzzheavier").next_refresh)
        self.adapter.upload.assert_not_called()

    def test_viking_download_link_after_verification(self):
        from fileever.browser import BrowserMinter
        minter = object.__new__(BrowserMinter)
        page = Mock()
        minter._new_page = Mock(return_value=page)
        minter._headers_from_page = Mock(return_value={})
        minter.timeout_ms = 5
        page.frames = []
        minter._turnstile_token = Mock(return_value="test")
        minter._wait_for = Mock(side_effect=[True, False])
        minter._channel_used = "test"
        page.url = "https://vikingfile.com/f/example"
        page.goto.return_value.status = 200
        page.get_attribute.return_value = "https://example.org/direct"
        page.inner_text.return_value = "4 B"
        link = minter.mint_vikingfile("example")
        self.assertEqual(link.url, "https://example.org/direct")
        with self.assertRaises(Challenge):
            minter.mint_vikingfile("example")
