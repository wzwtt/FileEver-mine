import json
import tempfile
import unittest
from contextlib import chdir, redirect_stdout
from datetime import timedelta
from io import StringIO
from pathlib import Path
from unittest.mock import patch

from fileever.ci import Publisher, gaps, git, merge_owned, plan, projection, worker
from fileever.cli import report_health
from fileever.config import Config
from fileever.ledger import Ledger
from fileever.models import Copy, FileRecord, OK, PRESENT, REPAIR_FAILED, MISSING, UNKNOWN
from fileever.util import iso, utcnow

BH, Z, V = "buzzheavier", "zerofs", "vikingfile"
POLICY = Config({}).policy
FUTURE = "2999-01-01T00:00:00Z"


def seed(key="f_one", count=2):
    r = FileRecord(key, "video.bin", 40 * 1024**3, sample_hash="known")
    for i in range(count):
        r.upsert_copy(Copy(BH, str(i), slot=i + 1, status=OK, next_check=FUTURE))
    return r


class PlannerTests(unittest.TestCase):
    def test_first_seed_gets_exclusive_bandwidth_and_priority(self):
        jobs = plan([seed(), seed("f_urgent", 1)], POLICY, limit=1)
        self.assertEqual([(j["key"], j["host"]) for j in jobs], [("f_urgent", BH)])
        self.assertEqual(plan([seed(count=1)], POLICY, Z), [])

    def test_zero_breaker_keeps_checks_and_never_stops_other_providers(self):
        now = utcnow()
        records = [seed(f"f_{i}") for i in range(6)]
        for r in records:
            r.upsert_copy(Copy(Z, "", status=REPAIR_FAILED, last_checked=iso(now),
                               error="upload failed (PartSessionGone) stage=transfer"))
        records[0].upsert_copy(Copy(Z, "live", status=PRESENT))
        jobs = plan(records, POLICY, now=now)
        self.assertEqual([j["mode"] for j in jobs if j["host"] == Z], ["patrol"])
        self.assertEqual(sum(j["host"] == V for j in jobs), 6)
        jobs = plan(records, POLICY, now=now + timedelta(hours=25))
        self.assertEqual(sum(j["host"] == Z and j["mode"] == "sync" for j in jobs), 1)

    def test_verify_cannot_upload(self):
        jobs = plan([seed()], POLICY, verify=True)
        self.assertEqual([(j["host"], j["mode"], j["cache"]) for j in jobs], [(BH, "verify", "")])

    def test_risk_and_execution_are_independent(self):
        r = seed()
        self.assertFalse(gaps(r, BH))
        with redirect_stdout(StringIO()):
            self.assertEqual(report_health([r]), 1)
            self.assertEqual(report_health([r], strict=False), 0)
            for c in r.copies:
                c.status = MISSING
            self.assertEqual(report_health([r], strict=False), 1)

    def test_same_slot_and_file_replacement_conflict(self):
        r = seed()
        expected = projection(r, BH)
        r.copies[0].id = "new"
        with self.assertRaises(ValueError):
            merge_owned(r, expected, seed(), BH)
        with self.assertRaises(ValueError):
            merge_owned(None, expected, r, BH)

    def test_patrol_only_records_loss_without_upload(self):
        from fileever.service import FileEverService
        from fileever.errors import NotFound
        with tempfile.TemporaryDirectory() as d:
            db = Ledger(d, POLICY)
            r = seed()
            r.upsert_copy(Copy(Z, "live", status=PRESENT))
            db.save(r)
            with patch("fileever.ci.Publisher"), patch.object(FileEverService, "_presence", side_effect=NotFound()), \
                    patch.object(FileEverService, "repair_file") as repair:
                worker(Config({}), db, [r], r.key, Z, "patrol")
                repair.assert_not_called()
            self.assertEqual(db.load(r.key).copy_for(Z).status, MISSING)

    def test_git_sibling_writes_and_stale_owner(self):
        with tempfile.TemporaryDirectory() as d, chdir(d):
            git("init", "--bare", "-q", "remote.git")
            git("init", "-q", "-b", "data", "seed")
            db = Ledger("seed", POLICY)
            r = seed()
            db.save(r)
            git("add", "files", cwd="seed")
            git("-c", "commit.gpgsign=false", "-c", "user.name=test", "-c", "user.email=test@example.org",
                "commit", "-qm", "seed", cwd="seed")
            git("push", "../remote.git", "data", cwd="seed")
            for runner in ("one", "two"):
                git("clone", "-qb", "data", "remote.git", runner)
                git("config", "commit.gpgsign", "false", cwd=runner)
            first, second = db.load(r.key), db.load(r.key)
            one, two = Publisher(first, Z, POLICY), Publisher(second, V, POLICY)
            stale = Publisher(second, Z, POLICY)
            first.upsert_copy(Copy(Z, "z1", status=PRESENT))
            second.upsert_copy(Copy(V, "v1", status=PRESENT))
            with chdir("one"):
                # Each read caps old 24h unknown retries to four hours.
                # Consecutive writes by one owner must compare equal after reload.
                target = first.copy_for(Z)
                target.status = UNKNOWN
                target.last_checked = iso()
                target.next_check = FUTURE
                one(first)
                target.last_checked = iso(utcnow() + timedelta(seconds=10))
                target.next_check = FUTURE
                one(first)
                target.status = PRESENT
                one(first)
            with chdir("two"):
                two(second)
                second.upsert_copy(Copy(Z, "bad", status=PRESENT))
                with self.assertRaises(ValueError):
                    stale(second)
            git("pull", "--ff-only", "../remote.git", "data", cwd="seed")
            saved = db.load(r.key)
            self.assertEqual([saved.copy_for(h).id for h in (Z, V)], ["z1", "v1"])
            self.assertTrue(json.loads(db.manifest_path.read_text())["files"][0]["complete"])
