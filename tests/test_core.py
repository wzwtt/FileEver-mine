from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from fileever.ledger import Ledger
from fileever.models import Copy, FileRecord, OK, MISSING
from fileever.queue import due_copies, due_keys, plan_batches


class LedgerTests(unittest.TestCase):
    def test_roundtrip_and_manifest(self):
        with tempfile.TemporaryDirectory() as tmp:
            ledger = Ledger(Path(tmp) / "data")
            ledger.ensure()
            record = FileRecord(key="f_abc123", name="test.bin", size=123)
            record.upsert_copy(Copy(host="buzzheavier", id="abc", status=OK, next_check="2000-01-01T00:00:00Z"))
            record.upsert_copy(Copy(host="buzzheavier", slot=2, id="def", status=OK, next_check="2000-01-01T00:00:00Z"))
            ledger.save(record)
            loaded = ledger.load("f_abc123")
            self.assertIsNotNone(loaded)
            assert loaded is not None
            self.assertEqual(loaded.name, "test.bin")
            self.assertEqual(loaded.ok_count, 2)
            manifest = ledger.rebuild_manifest()
            self.assertEqual(manifest["file_count"], 1)
            self.assertEqual(manifest["files"][0]["key"], "f_abc123")

    def test_merge_changes(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ledger = Ledger(root / "data")
            ledger.ensure()
            changes = root / "changes"
            changes.mkdir(parents=True)
            record = FileRecord(key="f_merge", name="merge.bin", size=1)
            Ledger(root / "runner").save(record, changes)
            self.assertTrue((changes / "f_merge.json").exists())
            self.assertIsNone(ledger.load("f_merge"))
            ledger.merge_changes(changes)
            self.assertIsNotNone(ledger.load("f_merge"))


    def test_stale_batch_cannot_revert_a_newer_link(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ledger = Ledger(root / "data")
            changes = root / "changes"
            record = FileRecord("f_test", "test", 1, copies=[Copy("buzzheavier", "old")])
            ledger.save(record)
            ledger.save(record, changes)
            ledger.save(record, changes)
            record.copies[0].id = "new"
            ledger.save(record)
            with self.assertRaisesRegex(ValueError, "Stale batch"):
                ledger.merge_changes(changes)
            self.assertEqual(ledger.load(record.key).copies[0].id, "new")


class QueueTests(unittest.TestCase):
    def test_due_and_batches(self):
        ready = FileRecord(key="f_ready", name="a", size=1)
        ready.upsert_copy(Copy(host="buzzheavier", id="1", status=OK, next_check="2000-01-01T00:00:00Z"))
        future = FileRecord(key="f_future", name="b", size=1)
        future.upsert_copy(Copy(host="zerofs", id="2", status=OK, next_check="2999-01-01T00:00:00Z"))
        missing = FileRecord(key="f_missing", name="c", size=1)
        missing.upsert_copy(Copy(host="vikingfile", id="3", status=MISSING))

        items = due_copies([ready, future, missing])
        self.assertEqual([r.key for r, _ in items], ["f_ready"])
        self.assertEqual(due_keys([ready, future, missing]), ["f_missing", "f_ready"])
        self.assertEqual(plan_batches(["a", "b", "c"], 2), [["a", "b"], ["c"]])


if __name__ == "__main__":
    unittest.main()
