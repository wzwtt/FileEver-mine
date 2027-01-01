import io
import os
import tempfile
from contextlib import redirect_stdout
from datetime import timedelta
from itertools import product
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import httpx

from fileever.browser import DirectLink
from fileever.cli import health_row, report_health, manual_links
from fileever.config import Config
from fileever.errors import NotFound
from fileever.hosts.base import UploadResult
from fileever.ledger import Ledger
from fileever.models import MISSING, OK, PRESENT, UNKNOWN, REPAIR_FAILED
from fileever.queue import due_keys
from fileever.service import FileEverService
from fileever.util import add_days, parse_iso

BH, Z, V = "buzzheavier", "zerofs", "vikingfile"


class PolicyTests(unittest.TestCase):
    def setUp(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.path = Path(tmp) / "seed.bin"
        self.path.write_bytes(b"test")
        self.ledger = Ledger(Path(tmp) / "data")
        self.ledger.ensure()
        self.browser = Mock()
        self.browser.mint.side_effect = self.mint
        self.service = self.enterContext(FileEverService(Config({}), self.ledger, browser=self.browser))
        self.service.client.close()
        self.service.client = httpx.Client(transport=httpx.MockTransport(self.transport))
        self.adapter = Mock()
        self.adapter.upload.side_effect = self.upload
        self.adapter.exists.side_effect = lambda fid: None if fid in self.dead else {"exist": True, "hash": fid, "size": 4}
        self.enterContext(patch("fileever.service.get_adapter", return_value=self.adapter))
        self.dead = set()
        self.uploads = []
        self.requests = []
        self.page_code = 200
        self.record = self.service.add_file(self.path)

    def mint(self, host, fid):
        if fid in self.dead:
            raise NotFound("HTTP 404")
        return DirectLink(host, fid, "https://bytes.example/" + fid)

    def transport(self, request):
        self.requests.append(request)
        if request.url.host == "bytes.example":
            a, b = map(int, request.headers["Range"][6:].split("-"))
            return httpx.Response(206, content=b"test"[a:b+1],
                                  headers={"Content-Range": f"bytes {a}-{b}/4"})
        fid = request.url.path.strip("/").split("/")[-1]
        return httpx.Response(404 if fid in self.dead else self.page_code,
                              html='<button id="download-btn">Get</button>')

    def upload(self, source, name, size, **kwargs):
        self.uploads.append((getattr(source, "url", None), source.read(0, size)))
        fid = str(len(self.uploads))
        return UploadResult(fid, "https://example.org/" + fid, size)

    def sync(self, host=None):
        self.service._link_cache.clear()
        self.service.sync([self.record.key], host)
        self.record = self.ledger.load(self.record.key)
        return self.record

    def expire(self, host, slot=1):
        copy = self.record.copy_for(host, slot)
        self.dead.add(copy.id)
        copy.next_check = None
        self.ledger.save(self.record)
        return copy.id

    def test_isolated_runner_retries_single_seed_before_upload(self):
        from fileever.errors import Transient
        self.service.deadline = float("inf")
        seed = self.record.copy_for(BH)
        self.browser.mint.side_effect = [Transient(), self.mint(BH, seed.id)]
        with patch("fileever.service.time.sleep") as sleep:
            result = self.sync(V)
        sleep.assert_called_once_with(10)
        self.assertEqual(result.copy_for(V).status, PRESENT)
        self.assertEqual(len(self.uploads), 2)


    def test_isolated_zerofs_runner_rechecks_unknown_buzzheavier_sibling(self):
        from fileever.errors import Challenge
        r = self.sync()
        first, second = r.copy_for(BH), r.copy_for(BH, 2)
        first.status = UNKNOWN
        target = r.copy_for(Z)
        target.id, target.status, target.next_check = "", REPAIR_FAILED, None
        target.error = "upload failed (UploadError)"
        self.ledger.save(r)
        self.browser.mint.reset_mock()
        def mint(host, fid):
            if fid == second.id:
                raise Challenge()
            return self.mint(host, fid)
        self.browser.mint.side_effect = mint
        result = self.sync(Z)
        self.assertEqual(result.copy_for(Z).status, PRESENT)
        self.assertEqual(self.uploads[-1][0], "https://bytes.example/" + first.id)
        self.assertEqual([call.args for call in self.browser.mint.call_args_list],
                         [(BH, second.id), (BH, first.id)])
        self.assertEqual(len(self.uploads), 5)

    def test_blocked_source_replaces_stale_error_without_upload(self):
        from fileever.errors import Challenge
        r = self.sync()
        r.copy_for(BH).status = UNKNOWN
        target = r.copy_for(Z)
        target.id, target.status, target.next_check = "", REPAIR_FAILED, None
        target.error = "upload failed (UploadError)"
        self.ledger.save(r)
        self.browser.mint.reset_mock()
        self.browser.mint.side_effect = Challenge()
        result = self.sync(Z)
        self.assertEqual(health_row(result)["blocked_uploads"], [Z])
        self.assertEqual(health_row(result)["failures"], {})
        self.assertEqual(self.browser.mint.call_count, 2)
        self.assertEqual(len(self.uploads), 4)

    def test_expired_source_reverified_and_checkpoint_reused(self):
        from fileever.errors import Challenge
        calls = []
        def interrupted(source, name, size, **kw):
            calls.append(kw["cursor"])
            if len(calls) == 1:
                kw["progress_cb"]("start", 0, 2)
                kw["on_progress"]({"done": [0], "upload_id": "private"})
                kw["progress_cb"]("part", 1, 2)
                raise Challenge("HTTP 403")
            return self.upload(source, name, size)
        self.adapter.upload.side_effect = interrupted
        r = self.sync(BH)
        self.assertEqual(calls, [None, {"done": [0], "upload_id": "private"}])
        self.assertEqual(r.ok_count, 2)
        self.assertNotIn("private", str(r.to_dict()))

    def test_encrypted_handoff_to_clean_runner(self):
        from fileever.resume import checkpoint
        from fileever.errors import SessionExpired
        from fileever.models import Copy
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        state = {"upload_id": "private-token", "done": [0]}
        copy = Copy(BH, "", slot=2)
        with patch.dict(os.environ, FILEEVER_RESUME_KEY="ab"*32, FILEEVER_RESUME_DIR=str(root)):
            checkpoint(self.record, copy, save=True, state=state)
            blob, = root.glob("*.json")
            self.assertNotIn("private-token", blob.read_text())
            self.assertIsNone(checkpoint(self.record, Copy(BH, "", slot=3)))
            with patch.dict(os.environ, FILEEVER_RESUME_KEY="cd"*32):
                self.assertIsNone(checkpoint(self.record, copy))
            with patch("fileever.resume.time.time", return_value=9999999999):
                self.assertIsNone(checkpoint(self.record, copy))
            calls = []
            def upload(source, name, size, **kw):
                calls.append(kw["cursor"])
                if len(calls) == 1:
                    raise SessionExpired("expired")
                return self.upload(source, name, size)
            self.adapter.upload.side_effect = upload
            self.assertEqual(self.sync(BH).ok_count, 2)
            self.assertEqual(calls, [state, None])
            self.assertIsNone(checkpoint(self.record, copy))
            self.assertNotIn("private-token", str(self.record.to_dict()))

    def test_scheduled_expired_part_restarts_once_in_fresh_region(self):
        from fileever.errors import PartSessionGone
        self.adapter.cfg = {"bucket_code": "e3"}
        calls = []
        def upload(source, name, size, **kw):
            calls.append((self.adapter.cfg["bucket_code"], kw["cursor"]))
            if len(calls) == 1:
                kw["progress_cb"]("start", 8, 364)
                kw["on_progress"]({"upload_id": "private"})
                raise PartSessionGone("ZeroFS part 10 rejected (HTTP 404)")
            return self.upload(source, name, size)
        self.adapter.upload.side_effect = upload
        with patch.dict(os.environ, FILEEVER_ZEROFS_FAILOVER="1"):
            r = self.sync(Z)
        self.assertEqual(calls, [("e3", None), ("e4", None)])
        self.assertEqual(r.copy_for(Z).status, PRESENT)
        self.assertNotIn("private", str(r.to_dict()))

    def test_rejected_upload_session_retains_part_and_http_code(self):
        from fileever.errors import SessionExpired
        def reject(*args, **kw):
            kw["progress_cb"]("start", 72, 130)
            raise SessionExpired("ZeroFS part 73 rejected (HTTP 403): private")
        self.adapter.upload.side_effect = reject
        result = self.sync(Z)
        error = health_row(result)["failures"][Z]
        self.assertIn("SessionExpired", error)
        self.assertIn("parts=72/130 HTTP=403 part=73", error)
        self.assertNotIn("private", error)

    def test_transfer_diagnostics_do_not_publish_tokens(self):
        from fileever.errors import UploadError
        def reject(*args, **kw):
            kw["progress_cb"]("start", 0, 2)
            raise UploadError("ZeroFS part HTTP 400: secret-token")
        self.adapter.upload.side_effect = reject
        r = self.sync(Z)
        error = health_row(r)["failures"][Z]
        self.assertIn("stage=transfer parts=0/2 HTTP=400", error)
        self.assertNotIn("secret-token", str(r.to_dict()))
        self.assertEqual(due_keys([r], host=Z, now=parse_iso(r.updated_at) + timedelta(hours=5)), [r.key])

    def test_manual_retry_only_bypasses_empty_failed_slot_cooldown(self):
        r = self.sync()
        target = r.copy_for(Z)
        target.status = REPAIR_FAILED
        target.next_check = add_days(r.updated_at, 1)
        with patch.dict(os.environ, FILEEVER_RETRY_FAILED="1"):
            self.assertEqual(due_keys([r], host=Z), [])
            target.id = ""
            target.pending_id = "pending"
            self.assertEqual(due_keys([r], host=Z), [])
            target.pending_id = None
            self.assertEqual(due_keys([r], host=Z), [r.key])
            self.ledger.save(r)
            self.assertEqual(self.sync(Z).copy_for(Z).status, PRESENT)
            self.assertEqual(len(self.uploads), 5)
        self.assertEqual(due_keys([r], host=Z), [])

    def test_one_local_then_three_cloud_uploads(self):
        self.assertEqual([c.id for c in self.record.copies], ["1"])
        self.assertEqual(self.uploads, [(None, b"test")])
        self.assertEqual(due_keys([self.record]), [self.record.key])
        r = self.sync()
        self.assertEqual(r.ok_count, 2)
        self.assertEqual([c.status for c in r.copies], [OK, OK, PRESENT, PRESENT])
        self.assertFalse(r.needs_repair)
        self.assertEqual(len(health_row(r)["copies"]), 4)
        self.assertEqual(self.uploads[1][0], "https://bytes.example/1")
        self.assertTrue(all(url and body == b"test" for url, body in self.uploads[1:]))
        self.assertEqual([c.id for c in r.copies], ["1", "2", "3", "4"])
        self.assertEqual(due_keys([r]), [])
        self.assertTrue(all(call.args[0] == BH for call in self.browser.mint.call_args_list))
        self.assertEqual(len(self.uploads), 4)

    def test_third_due_exactly_once_after_verified_pair(self):
        r = self.sync()
        due = r.third_due[BH]
        self.assertEqual(due, add_days(r.copy_for(BH, 2).last_ok, 3))
        self.assertEqual(r.waiting_thirds, {BH: due})
        with redirect_stdout(io.StringIO()), patch.dict(os.environ, {"GITHUB_STEP_SUMMARY": ""}):
            self.assertEqual(report_health([r]), 0)
        deadline = parse_iso(due)
        with patch("fileever.util.utcnow", return_value=deadline - timedelta(seconds=1)):
            r = self.sync()
            self.assertEqual(r.third_due[BH], due)
            self.assertEqual(len(self.uploads), 4)
            self.assertEqual(due_keys([r]), [])
            self.assertEqual(due_keys([r], now=deadline), [r.key])
            self.assertEqual(due_keys([r], host=Z, now=deadline), [])
        with patch("fileever.util.utcnow", return_value=deadline):
            r = self.ledger.load(r.key)
            self.assertEqual((r.quorum, r.needs_repair), (3, True))
            self.service.sync([r.key], verify_only=True)
            self.assertEqual(len(self.uploads), 4)
            r = self.sync()
            self.assertFalse(r.needs_repair)
            self.assertEqual(r.waiting_thirds, {})
            self.assertEqual(r.ok_count, 3)
            self.assertEqual(len({c.id for c in r.ok_copies}), 3)
            self.assertEqual(len(self.uploads), 5)
            self.assertIn(self.uploads[-1][0], ["https://bytes.example/1", "https://bytes.example/2"])
            self.sync()
            self.assertEqual(len(self.uploads), 5)

    def mature(self):
        r = self.sync()
        r.third_due[BH] = "2000-01-01T00:00:00Z"
        self.ledger.save(r)
        return self.sync()

    def test_recheck_third_after_challenge_without_reupload(self):
        from fileever.errors import Challenge
        r = self.mature()
        third = r.copy_for(BH, 3)
        original = third.id
        third.status, third.last_ok = UNKNOWN, None
        self.ledger.save(r)
        self.browser.mint.side_effect = Challenge()
        self.assertEqual(self.service.recheck_unknown(self.ledger.all()), 1)
        self.assertEqual(self.ledger.load(r.key).copy_for(BH, 3).status, UNKNOWN)
        self.browser.mint.side_effect = self.mint
        self.assertEqual(self.service.recheck_unknown(self.ledger.all(), Z), 0)
        self.assertEqual(self.service.recheck_unknown(self.ledger.all()), 1)
        restored = self.ledger.load(r.key)
        self.assertEqual(restored.copy_for(BH, 3).id, original)
        self.assertEqual(restored.ok_count, 3)
        self.assertEqual(self.service.recheck_unknown(self.ledger.all()), 0)
        self.assertEqual(len(self.uploads), 5)

    def test_recheck_preserves_loss_and_hash_rules(self):
        r = self.mature()
        r.copy_for(BH, 3).status = UNKNOWN
        r.copy_for(BH, 2).status = UNKNOWN
        self.dead.add(r.copy_for(BH, 2).id)
        with patch.object(self.service, "_sample_ok", return_value=False):
            self.assertEqual(self.service.recheck_unknown([r]), 2)
        self.assertEqual(r.copy_for(BH, 2).status, MISSING)
        self.assertEqual(r.copy_for(BH, 3).status, REPAIR_FAILED)
        self.assertEqual(self.service.recheck_unknown([r]), 0)
        self.assertEqual(len(self.uploads), 5)

    def test_legacy_pair_anchor_survives_patrol_and_readd(self):
        import json
        r = self.sync()
        old = r.to_dict()
        del old["third_due"]
        self.ledger.path_for(r.key).write_text(json.dumps(old))
        migrated = self.ledger.load(r.key)
        self.assertEqual(migrated.third_due, r.third_due)
        self.expire(BH, 2)
        self.sync()
        self.assertEqual(self.service.add_file(self.path).third_due, r.third_due)

    def test_all_32_mature_loss_combinations(self):
        original = self.mature()
        self.assertEqual(len(original.copies), 5)
        for flags in product([False, True], repeat=5):
            with self.subTest(lost=flags):
                r = type(original).from_dict(original.to_dict())
                self.dead = {c.id for c, lost in zip(r.copies, flags) if lost}
                for c in r.copies:
                    c.next_check = None
                no_source = all(c.id in self.dead for c in r.ok_copies)
                self.ledger.save(r)
                before = len(self.uploads)
                result = self.sync()
                self.assertEqual(result.needs_repair, no_source)
                self.assertEqual(result.needs_manual_recovery, no_source)
                self.assertEqual(result.lost_triples, [BH] if no_source else [])
                self.assertEqual(len(self.uploads) - before, 0 if no_source else sum(flags))
                if no_source:
                    self.assertEqual(set(manual_links(result)), {
                        c.host for c in original.copies if c.host != BH and c.id not in self.dead})
                else:
                    self.assertEqual(result.ok_count, 3)
                    self.assertTrue(all(c.id not in self.dead for c in result.copies))

    def test_loss_rechecks_listings_and_alerts_only_confirmed_public_urls(self):
        r = self.mature()
        for n in (1, 2, 3):
            self.expire(BH, n)
        self.dead.add(r.copy_for(Z).id)  # Listing was present and is not due yet.
        r.copy_for(V).url = "https://example.org/unsafe?token=secret"
        self.ledger.save(r)
        r = self.sync()
        self.assertEqual(r.copy_for(Z).status, MISSING)
        summary = self.path.parent / "summary.md"
        with patch.dict(os.environ, {"GITHUB_STEP_SUMMARY": str(summary)}), redirect_stdout(io.StringIO()) as out:
            self.assertEqual(report_health([r]), 1)
        self.assertIn("::error title=FileEver::", out.getvalue())
        for text in (out.getvalue(), summary.read_text(encoding="utf-8")):
            self.assertIn("三份可读副本均已丢失", text)
            self.assertIn("https://vikingfile.com/f/4", text)
            self.assertNotIn("zerofs.link", text)
            self.assertNotIn("secret", text)
            self.assertNotIn(r.name, text)
        self.assertEqual(len(self.uploads), 5)
        self.service.add_file(self.path)
        r = self.sync()
        self.assertEqual(r.ok_count, 2)
        self.assertIn(BH, r.waiting_thirds)
        self.assertFalse(r.needs_repair)

    def test_actions_command_returns_error_with_both_links_or_explicit_empty_message(self):
        from fileever.cli import main
        self.mature()
        for n in (1, 2, 3):
            self.expire(BH, n)
        self.sync()
        summary = self.path.parent / "actions.md"
        for gone in (False, True):
            if gone:
                self.expire(Z)
                self.expire(V)
                self.sync()
            summary.write_text("")
            with patch.dict(os.environ, {"GITHUB_STEP_SUMMARY": str(summary)}), redirect_stdout(io.StringIO()) as out:
                self.assertEqual(main(["--data-dir", str(self.ledger.root), "status", "--health"]), 1)
            report = summary.read_text(encoding="utf-8")
            for text in (out.getvalue(), report):
                if gone:
                    self.assertNotIn("https://", text)
                    self.assertIn("没有确认存在", text)
                else:
                    self.assertIn("https://zerofs.link/f/3/", text)
                    self.assertIn("https://vikingfile.com/f/4", text)
            if not gone:
                self.assertIn("[zerofs](https://zerofs.link/f/3/)", report)

    def test_unknown_third_does_not_claim_total_loss(self):
        from fileever.errors import Challenge
        r = self.mature()
        for slot in (1, 2):
            self.expire(BH, slot)
        r.copy_for(BH, 3).next_check = None
        self.ledger.save(r)
        def mint(host, fid):
            if fid not in self.dead:
                raise Challenge()
            return self.mint(host, fid)
        self.browser.mint.side_effect = mint
        result = self.sync()
        self.assertEqual(result.copy_for(BH, 3).status, UNKNOWN)
        self.assertFalse(result.needs_manual_recovery)
        self.assertEqual(manual_links(result), {})
        self.assertEqual(len(self.uploads), 5)

    def test_independent_third_deadlines(self):
        cfg = Config({"replica_policy": {Z: "read_write"}})
        self.service.config = cfg
        self.ledger.policy = cfg.policy
        r = self.sync()
        self.assertEqual(set(r.third_due), {BH, Z})
        r.third_due[Z] = "2000-01-01T00:00:00Z"
        self.ledger.save(r)
        r = self.sync()
        self.assertEqual((r.quorum, r.ok_count), (5, 5))
        self.assertIsNone(r.copy_for(BH, 3))
        self.assertEqual(r.copy_for(Z, 3).status, OK)
        self.assertTrue(self.uploads[-1][0].endswith(tuple("/" + r.copy_for(Z, i).id for i in (1, 2))))

    def test_fresh_runner_needs_only_published_json(self):
        import shutil
        from fileever.cli import main

        root = self.path.parent
        runner = root / "runner"
        shutil.copytree(self.ledger.root, runner)
        self.path.unlink()
        batches, changes = root / "batches", root / "changes"
        base = ["--config", str(root / "defaults.yml"), "--data-dir", str(runner)]
        with redirect_stdout(io.StringIO()), patch("fileever.service.BrowserMinter", return_value=self.browser), patch(
            "fileever.service.make_client", side_effect=lambda *args: httpx.Client(transport=httpx.MockTransport(self.transport))
        ):
            self.assertEqual(main([*base, "plan", "--batches-dir", str(batches)]), 0)
            self.assertEqual(main([*base, "sync", "--batch-file", str(batches / "batch-1.json"),
                                   "--changes-dir", str(changes), "--json"]), 0)
            base[-1] = str(self.ledger.root)
            self.assertEqual(main([*base, "merge", "--changes-dir", str(changes)]), 0)
            self.assertEqual(main([*base, "status", "--health"]), 0)
            for command in ("check", "keepalive"):
                self.assertEqual(main([*base, command, "--json"]), 0)
        self.assertEqual([url is None for url, _ in self.uploads], [True, False, False, False])
        self.assertFalse(self.ledger.load(self.record.key).needs_repair)

    def test_repeat_add_reuses_seed_and_surviving_sibling(self):
        self.service.add_file(self.path)
        self.assertEqual(len(self.uploads), 1)
        self.sync()
        self.expire(BH)
        self.service._link_cache.clear()
        self.service.sync([self.record.key], verify_only=True)
        self.service.add_file(self.path)
        self.assertEqual(len(self.uploads), 4)
        self.assertFalse(self.sync().needs_repair)
        self.assertEqual(self.uploads[-1][0], "https://bytes.example/2")

    def test_reseed_after_total_loss(self):
        for c in self.sync().copies:
            self.expire(c.host, c.slot)
        self.assertTrue(all(c.status == "lost" for c in self.sync().copies))
        r = self.service.add_file(self.path)
        self.assertEqual(r.ok_count, 1)
        self.assertEqual(due_keys([r]), [r.key])
        self.assertFalse(self.sync().needs_repair)
        self.assertEqual([url is None for url, _ in self.uploads[4:]], [True, False, False, False])

    def test_healthy_links_do_not_rotate_on_old_deadline(self):
        for c in self.sync().copies:
            c.next_check = None
            c.next_refresh = "2000-01-01T00:00:00Z"
        self.ledger.save(self.record)
        self.assertFalse(self.sync().needs_repair)
        self.assertEqual(len(self.uploads), 4)
        self.assertEqual(due_keys([self.record]), [])

    def test_both_slots_recover_from_the_other(self):
        self.sync()
        for slot in (1, 2):
            survivor = self.record.copy_for(BH, 3-slot).id
            old = self.expire(BH, slot)
            r = self.sync()
            self.assertEqual(self.uploads[-1], ("https://bytes.example/" + survivor, b"test"))
            self.assertNotEqual(r.copy_for(BH, slot).id, old)
            self.assertEqual(r.copy_for(BH, 3-slot).id, survivor)
            self.assertFalse(r.needs_repair)
        self.assertEqual(len(self.uploads), 6)

    def test_both_write_only_rebuilt_by_verified_peer(self):
        self.sync()
        for host in (Z, V):
            old = self.expire(host)
            r = self.sync(host)
            self.assertNotEqual(r.copy_for(host).id, old)
            self.assertEqual(r.copy_for(host).status, PRESENT)
            self.assertIn(self.uploads[-1][0], ["https://bytes.example/1", "https://bytes.example/2"])
        self.assertTrue(all(call.args[0] == BH for call in self.browser.mint.call_args_list))

    def test_no_source_preserves_write_only(self):
        self.sync()
        for slot in (1, 2):
            self.expire(BH, slot)
        r = self.sync()
        self.assertEqual(r.ok_count, 0)
        self.assertTrue(r.needs_repair)
        self.assertEqual([c.status for c in r.copies], [MISSING, MISSING, PRESENT, PRESENT])
        self.assertEqual(len(self.uploads), 4)

    def test_challenge_does_not_trigger_upload(self):
        self.sync()
        self.page_code = 403
        c = self.record.copy_for(Z)
        c.next_check = None
        c.next_refresh = "2000-01-01T00:00:00Z"
        self.ledger.save(self.record)
        r = self.sync()
        self.assertEqual(r.copy_for(Z).status, UNKNOWN)
        self.assertTrue(r.needs_repair)
        self.assertEqual(len(self.uploads), 4)
        self.assertEqual(due_keys([r]), [])

    def test_duplicate_id_not_counted_twice(self):
        self.sync()
        self.expire(BH, 2)
        self.adapter.upload.side_effect = None
        self.adapter.upload.return_value = UploadResult("1", "", 4)
        r = self.sync()
        self.assertEqual(r.ok_count, 1)
        self.assertEqual(r.copy_for(BH, 2).status, REPAIR_FAILED)
        self.assertEqual(r.copy_for(BH).id, "1")

    def test_old_record_migrates_without_replacing_existing_ids(self):
        r = self.sync()
        old = r.to_dict()
        old.pop("replica_policy")
        old["copies"].pop(1)
        for c in old["copies"]:
            c.pop("slot")
            c["status"] = UNKNOWN
        import json
        self.ledger.path_for(r.key).write_text(json.dumps(old))
        self.assertEqual(due_keys(self.ledger.all()), [r.key])
        r = self.sync()
        self.assertEqual([r.copy_for(h).id for h in (BH,Z,V)], ["1","3","4"])
        self.assertEqual(r.copy_for(BH, 2).id, "5")
        self.assertFalse(r.needs_repair)

    def test_multiple_readable_hosts(self):
        cfg = Config({"replica_policy": {Z: "read_write"}})
        self.service.config = cfg
        self.ledger.policy = cfg.policy
        r = self.sync()
        self.assertEqual((r.ok_count, r.quorum), (4, 4))
        self.assertEqual(len(r.copies), 5)
        self.assertFalse(r.needs_repair)
        self.expire(Z)
        self.sync()
        self.assertEqual(self.uploads[-1][0], "https://bytes.example/" + r.copy_for(Z, 2).id)

    def test_all_sixteen_link_loss_combinations(self):
        original = self.sync()
        for flags in product([False, True], repeat=4):
            with self.subTest(lost=flags):
                self.record = type(original).from_dict(original.to_dict())
                self.dead = {c.id for c, lost in zip(self.record.copies, flags) if lost}
                for c in self.record.copies:
                    c.next_check = None
                self.ledger.save(self.record)
                prior = len(self.uploads)
                r = self.sync()
                no_source = all(flags[:2])
                self.assertEqual(r.needs_repair, no_source)
                self.assertEqual(len(self.uploads)-prior, 0 if no_source else sum(flags))
                if not no_source:
                    self.assertEqual(r.ok_count, 2)
                    self.assertTrue(all(c.id not in self.dead for c in r.copies))
                if all(flags):
                    self.assertTrue(all(c.status == "lost" for c in r.copies))

    def test_two_platforms_prefer_their_own_surviving_link(self):
        cfg = Config({"replica_policy": {Z: "read_write"}})
        self.service.config = cfg
        self.ledger.policy = cfg.policy
        self.sync()
        self.expire(BH, 2)
        self.expire(Z, 2)
        self.sync()
        self.assertEqual([url for url, _ in self.uploads[-2:]],
                         ["https://bytes.example/" + self.record.copy_for(h).id for h in (BH, Z)])

    def test_minified_listing_matches_only_real_download_controls(self):
        self.sync()
        for html, status in [
            ("<button hx-post=download hx-swap=none id=download-btn>Get</button>", PRESENT),
            ("<button id='download-btn'>Get</button>", PRESENT),
            ("""<script>let s = '<button id="download-btn">';</script>""", UNKNOWN),
            ("<!-- <button id=download-btn> -->", UNKNOWN),
            ("<button data-id=download-btn>Get</button>", UNKNOWN),
            ("<button id=download-btn-other>Get</button>", UNKNOWN),
        ]:
            with self.subTest(html=html):
                self.service.client.close()
                self.service.client = httpx.Client(transport=httpx.MockTransport(
                    lambda request: httpx.Response(200, html=html)))
                copy = self.record.copy_for(Z)
                self.assertEqual(self.service.check_copy(self.record, copy).status, status)
        self.assertEqual(len(self.uploads), 4)

    def test_write_only_page_probe_rejects_generic_html(self):
        self.sync()
        self.service.client.close()
        self.service.client = httpx.Client(transport=httpx.MockTransport(
            lambda request: httpx.Response(200, html="<html>challenge</html>")))
        self.record.copy_for(Z).next_check = None
        self.ledger.save(self.record)
        self.assertEqual(self.sync().copy_for(Z).status, UNKNOWN)
        self.assertEqual(len(self.uploads), 4)

    def test_single_page_404_repairs_without_rechecking_old_link(self):
        self.sync()
        old = self.expire(Z)
        self.requests.clear()
        restored = self.sync().copy_for(Z)
        self.assertEqual(restored.status, PRESENT)
        self.assertNotEqual(restored.id, old)
        self.assertEqual(sum(r.url.path == f"/f/{old}/" for r in self.requests), 1)

    def test_404_marks_missing_even_in_verify_only(self):
        self.sync()
        self.expire(BH, 2)
        self.service._link_cache.clear()
        self.service.sync([self.record.key], verify_only=True)
        dead = self.ledger.load(self.record.key).copy_for(BH, 2)
        self.assertEqual((dead.status, dead.missing_hits, dead.error), (MISSING, 1, "HTTP 404 confirmed"))
        self.assertEqual(len(self.uploads), 4)

    def test_410_requires_confirmation(self):
        self.sync()
        self.page_code = 410
        c = self.record.copy_for(Z)
        self.service.check_copy(self.record, c)
        self.assertEqual((c.status, c.missing_hits), (UNKNOWN, 1))
        self.service.check_copy(self.record, c)
        self.assertEqual((c.status, c.missing_hits), (MISSING, 2))

    def test_retired_key_is_skipped_without_deletion(self):
        from fileever.cli import selected_keys
        from contextlib import chdir
        from types import SimpleNamespace
        with chdir(self.path.parent):
            Path(".fileever-ignore").write_text(self.record.key)
            for verify in (False, True):
                args = SimpleNamespace(host=None, verify_only=verify)
                self.assertEqual(selected_keys(self.ledger, self.service.config, args), [])
            self.assertIsNotNone(self.ledger.load(self.record.key))
