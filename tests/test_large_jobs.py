import io
import json
import os
import shutil
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from fileever.cli import main
from fileever.config import Config
from fileever.hosts.base import HttpSource
from fileever.ledger import Ledger
from fileever.models import Copy, FileRecord, OK, PRESENT
from fileever.util import parallel_map


class LargeJobs(unittest.TestCase):
    def test_large_seed_is_split_and_merged_without_overwriting_peers(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        policy = Config({}).policy
        ledger = Ledger(root / "data", policy)
        seed = Copy("buzzheavier", "s", status=OK, next_check="2999-01-01T00:00:00Z")
        r = FileRecord("f_big", "big", 64 * 1024**3, copies=[seed], sample_hash="known")
        ledger.save(r)
        with redirect_stdout(io.StringIO()):
            self.assertEqual(main(["--config", str(root / "default.yml"), "--data-dir", str(ledger.root),
                                   "plan", "--batches-dir", str(root / "plan")]), 0)
        batches = sorted((root / "plan").glob("*.json"))
        self.assertEqual(len(batches), 3)
        for plan in batches:
            job = json.loads(plan.read_text())
            host = job["target"]
            self.assertEqual(job["keys"], [r.key])
            folder = root / host
            shutil.copytree(ledger.root, folder)
            runner = Ledger(folder, policy)
            local = runner.load(r.key)
            if host == "buzzheavier":
                local.upsert_copy(Copy(host, "s2", slot=2, status=OK))
            else:
                local.copies[0].id = "stale-source"
                local.upsert_copy(Copy(host, host, status=PRESENT))
            runner.save(local, root / "incoming" / host)
        self.assertEqual(ledger.merge_changes(root / "incoming"), 1)
        saved = ledger.load(r.key)
        self.assertFalse(saved.needs_repair)
        self.assertEqual(saved.copy_for("buzzheavier").id, "s")
        self.assertIn("buzzheavier", saved.third_due)
        with self.assertRaisesRegex(ValueError, "Stale batch"):
            ledger.merge_changes(root / "incoming")

    def test_healthy_large_patrol_reserves_time_for_unexpected_repairs(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        ledger = Ledger(root / "data", Config({}).policy)
        for key, gib in (("f_first", 60), ("f_second", 45)):
            copies = [Copy("buzzheavier", str(i), slot=i, status=OK,
                           next_check="2999-01-01T00:00:00Z") for i in (1, 2)]
            copies += [Copy(host, host, status=PRESENT) for host in ("zerofs", "vikingfile")]
            r = FileRecord(key, "big", gib * 1024**3, copies=copies, sample_hash="known")
            ledger.save(r)
            self.assertFalse(ledger.load(key).needs_repair)
        for folder, flags, count in (("all", [], 4), ("one", ["--host", "zerofs"], 2),
                                     ("verify", ["--verify-only"], 1)):
            with redirect_stdout(io.StringIO()):
                self.assertEqual(main(["--config", str(root / "default.yml"), "--data-dir",
                                       str(ledger.root), "plan", "--batches-dir", str(root / folder),
                                       *flags]), 0)
            jobs = [json.loads(p.read_text()) for p in (root / folder).glob("*.json")]
            self.assertEqual(len(jobs), count)
            if folder != "verify":
                self.assertTrue(all(len(job["keys"]) == 1 for job in jobs))
            if folder == "all":
                self.assertCountEqual([job["target"] for job in jobs], ["zerofs", "vikingfile"] * 2)

    def test_oversized_put_uses_ordered_subranges(self):
        source = HttpSource(None, "url", 120, workers=3)
        source.window = 10
        def read(client, url, start, end, headers):
            self.assertLessEqual(end - start + 1, 10)
            return bytes(range(start, end+1))
        with patch("fileever.hosts.base.read_range_retry", read):
            self.assertEqual(source.read(13, 103), bytes(range(13, 116)))

    def test_split_failed_source_range_only(self):
        from fileever.errors import SourceReadError, Transient
        source = HttpSource(None, "url", 10**8)
        spans = []
        def read(client, url, start, end, headers):
            spans.append((start, end))
            if len(spans) == 1:
                raise Transient("HTTP 500")
            return b"a" if start == 17 else b"b"
        length = 8 * 1024**2 + 1
        with patch("fileever.hosts.base.read_range_retry", read):
            self.assertEqual(source.read(17, length), b"ab")
        self.assertEqual(spans, [(17, 16+length), (17, 16+length//2), (17+length//2, 16+length)])
        with patch("fileever.hosts.base.read_range_retry", side_effect=Transient("HTTP 500 secret")):
            with self.assertRaisesRegex(SourceReadError, "^HTTP 500$"):
                source.read(0, 1)

    def test_fail_fast_and_memory_bound(self):
        with patch.dict(os.environ, {"FILEEVER_TRANSFER_WORKERS": "6"}):
            cfg = Config({})
            self.assertEqual([cfg.transfer_workers(n * 1024**2) for n in (64, 128, 1024)], [6, 4, 1])
        calls = []
        def fail(i):
            calls.append(i)
            raise ValueError
        with self.assertRaises(ValueError):
            parallel_map(fail, range(500), workers=3)
        self.assertLessEqual(len(calls), 3)
