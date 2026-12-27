from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest import mock

from fileever.config import Config
from fileever.errors import SessionExpired, Transient
from fileever.hosts.base import UploadResult
from fileever.ledger import Ledger
from fileever.models import Copy, FileRecord, MISSING, OK, REPAIR_FAILED, UNKNOWN
from fileever.service import FileEverService


def make_config(data_dir: str) -> Config:
    return Config({
        "replica_policy": "legacy",
        "data_dir": data_dir,
        "part_size_mb": 1,
        "timeout": 5,
        "upload_workers": 1,
        "quorum": 3,
        "hosts": {"buzzheavier": {"enabled": True}},
    })


class AddHostsConfigTests(unittest.TestCase):
    def test_default_is_one(self):
        self.assertEqual(Config({}).add_hosts, 1)

    def test_variants(self):
        self.assertEqual(Config({"add_hosts": "all"}).add_hosts, "all")
        self.assertEqual(Config({"add_hosts": "ALL"}).add_hosts, "all")
        self.assertEqual(Config({"add_hosts": ["vikingfile", "zerofs"]}).add_hosts, ["vikingfile", "zerofs"])
        self.assertEqual(Config({"add_hosts": 3}).add_hosts, 3)
        self.assertEqual(Config({"add_hosts": 0}).add_hosts, 1)
        self.assertEqual(Config({"add_hosts": "junk"}).add_hosts, ["junk"])
        self.assertEqual(Config({"add_hosts": None}).add_hosts, 1)


class FakeAdapter:
    name = "buzzheavier"

    def __init__(self, behavior):
        self.behavior = behavior
        self.calls: list[dict] = []
        self.progress_events: list[tuple] = []

    def upload(self, source, name, size, cursor=None, on_progress=None, progress_cb=None):
        self.calls.append({"name": name, "size": size, "cursor": cursor})
        if progress_cb:
            self.progress_events.append(("start", 0, 1))
            self.progress_events.append(("part", 1, 1))
        return self.behavior(source, name, size, cursor, on_progress)


class ServiceTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = tmp.name
        self.config = make_config(self.tmp)
        self.ledger = Ledger(Path(self.tmp) / "data")
        self.ledger.ensure()
        self.src = Path(self.tmp) / "hello.bin"
        self.src.write_bytes(b"hello fileever")
        self.adapter = FakeAdapter(self._ok_behavior)
        patcher = mock.patch("fileever.service.get_adapter", return_value=self.adapter)
        patcher.start()
        self.addCleanup(patcher.stop)

    @staticmethod
    def _ok_behavior(source, name, size, cursor, on_progress):
        return UploadResult(id="x1", url="https://h/x1", size=size)

    def test_add_file_upload_and_ledger(self):
        with FileEverService(self.config, self.ledger) as service:
            record = service.add_file(self.src, hosts=["buzzheavier"], verify=False)

        self.assertEqual(len(record.copies), 1)
        copy = record.copies[0]
        self.assertEqual(copy.status, UNKNOWN)  # verify=False skips the browser check
        self.assertEqual(copy.id, "x1")
        self.assertIsNone(copy.part_cursor)
        self.assertEqual(self.adapter.calls[0]["name"], "hello.bin")
        loaded = self.ledger.load(record.key)
        self.assertIsNotNone(loaded)
        assert loaded is not None
        self.assertEqual(loaded.copies[0].id, "x1")
        manifest = self.ledger.rebuild_manifest()
        self.assertEqual(manifest["file_count"], 1)

    def test_failed_upload_persists_cursor_for_resume(self):
        state = {"v": 1, "part_size": 4, "part_count": 2, "done": [0]}

        def behavior(source, name, size, cursor, on_progress):
            if on_progress:
                on_progress(state)
            raise Transient("boom mid-transfer")

        self.adapter.behavior = behavior
        with FileEverService(self.config, self.ledger) as service:
            record = service.add_file(self.src, hosts=["buzzheavier"], verify=False)

        self.assertEqual(record.copies[0].status, REPAIR_FAILED)
        loaded = self.ledger.load(record.key)
        assert loaded is not None
        self.assertEqual(loaded.copies[0].part_cursor, state)

    def test_second_add_resumes_with_saved_cursor(self):
        calls = {"n": 0}
        seen_cursors = []

        def behavior(source, name, size, cursor, on_progress):
            seen_cursors.append(cursor)
            calls["n"] += 1
            if calls["n"] == 1:
                if on_progress:
                    on_progress({"v": 1, "part_size": 4, "part_count": 2, "done": [0]})
                raise Transient("boom mid-transfer")
            return UploadResult(id="x2", url="https://h/x2", size=size)

        self.adapter.behavior = behavior
        with FileEverService(self.config, self.ledger) as service:
            first = service.add_file(self.src, hosts=["buzzheavier"], verify=False)
            second = service.add_file(self.src, hosts=["buzzheavier"], verify=False)

        self.assertEqual(first.key, second.key)  # content-addressed key
        self.assertEqual(seen_cursors[0], None)
        self.assertEqual(seen_cursors[1], {"v": 1, "part_size": 4, "part_count": 2, "done": [0]})
        self.assertEqual(second.copies[0].status, UNKNOWN)
        self.assertIsNone(second.copies[0].part_cursor)
        self.assertEqual(second.copies[0].id, "x2")

    def test_session_expired_clears_cursor(self):
        def behavior(source, name, size, cursor, on_progress):
            if on_progress:
                on_progress({"v": 1, "part_size": 4, "part_count": 2, "done": [0]})
            raise SessionExpired("host forgot the session")

        self.adapter.behavior = behavior
        with FileEverService(self.config, self.ledger) as service:
            record = service.add_file(self.src, hosts=["buzzheavier"], verify=False)

        self.assertEqual(record.copies[0].status, REPAIR_FAILED)
        loaded = self.ledger.load(record.key)
        assert loaded is not None
        self.assertIsNone(loaded.copies[0].part_cursor)

    def test_repair_skipped_when_size_unknown(self):
        record = FileRecord(key="f_nosize", name="x.bin", size=0)
        record.upsert_copy(Copy(host="buzzheavier", id="a", status=MISSING))
        self.ledger.save(record)
        with FileEverService(self.config, self.ledger) as service:
            service.repair_file(record)
        self.assertIn("size unknown", record.notes)
        self.assertEqual(self.adapter.calls, [])

    def test_repair_marks_lost_when_no_healthy_source(self):
        record = FileRecord(key="f_lost", name="x.bin", size=10)
        record.upsert_copy(Copy(host="buzzheavier", id="a", status=MISSING))
        self.ledger.save(record)
        with FileEverService(self.config, self.ledger) as service:
            service.repair_file(record)
        self.assertEqual([c.status for c in record.copies], ["lost"])
        self.assertEqual(self.adapter.calls, [])

    def test_add_uploads_seed_host_only_and_needs_repair(self):
        made: list[str] = []

        def factory(name, _config):
            made.append(name)
            return FakeAdapter(self._ok_behavior)

        config = make_config(self.tmp)
        config.raw["hosts"] = {
            "buzzheavier": {"enabled": True},
            "zerofs": {"enabled": True},
            "vikingfile": {"enabled": True},
        }
        with FileEverService(config, self.ledger) as service:
            with mock.patch("fileever.service.get_adapter", side_effect=factory):
                record = service.add_file(self.src, verify=False)

        self.assertEqual(made, ["buzzheavier"])  # first enabled host only
        self.assertEqual(len(record.copies), 1)
        self.assertTrue(record.needs_repair)  # CI will replicate to the rest

    def test_add_hosts_all_uploads_everywhere(self):
        made: list[str] = []

        def factory(name, _config):
            made.append(name)
            return FakeAdapter(self._ok_behavior)

        config = make_config(self.tmp)
        config.raw["add_hosts"] = "all"
        config.raw["hosts"] = {
            "buzzheavier": {"enabled": True},
            "zerofs": {"enabled": True},
            "vikingfile": {"enabled": False},
        }
        with FileEverService(config, self.ledger) as service:
            with mock.patch("fileever.service.get_adapter", side_effect=factory):
                record = service.add_file(self.src, verify=False)

        self.assertEqual(made, ["buzzheavier", "zerofs"])  # enabled hosts only

    def test_add_explicit_hosts_override_config(self):
        made: list[str] = []

        def factory(name, _config):
            made.append(name)
            return FakeAdapter(self._ok_behavior)

        config = make_config(self.tmp)
        config.raw["hosts"] = {
            "buzzheavier": {"enabled": True},
            "zerofs": {"enabled": True},
            "vikingfile": {"enabled": True},
        }
        with FileEverService(config, self.ledger) as service:
            with mock.patch("fileever.service.get_adapter", side_effect=factory):
                record = service.add_file(self.src, hosts=["vikingfile"], verify=False)

        self.assertEqual(made, ["vikingfile"])
        self.assertEqual(record.copies[0].host, "vikingfile")

    def test_plain_ledger_and_manifest(self):
        from hashlib import sha256
        from fileever.util import sample_hash
        with FileEverService(self.config, self.ledger) as service:
            record = service.add_file(self.src, verify=False)
        digest = sha256(self.src.read_bytes()).hexdigest()
        self.assertEqual(record.key, "f_" + digest[:16])
        saved = self.ledger.load(record.key)
        self.assertEqual(saved.sha256, digest)
        self.assertEqual(saved.name, self.src.name)
        self.assertEqual(saved.sample_hash, sample_hash(self.src.read_bytes(), b""))
        self.assertEqual(saved.copies[0].url, "https://h/x1")
        self.assertEqual(self.ledger.rebuild_manifest()["files"][0]["name"], self.src.name)

    def test_old_keyed_sample_is_not_accepted(self):
        record = FileRecord("f_old", "anon:old", 4, sample_hash="v2:old")
        copy = Copy("buzzheavier", "existing", status="ok")
        with FileEverService(self.config, self.ledger, browser=mock.Mock()) as service:
            service.check_copy(record, copy)
            service.browser.mint.assert_not_called()
        self.assertEqual(copy.status, UNKNOWN)
        self.assertEqual(record.sample_hash, "v2:old")

    def test_upload_uses_real_name_by_default(self):
        with FileEverService(self.config, self.ledger) as service:
            service.add_file(self.src, hosts=["buzzheavier"], verify=False)
        self.assertEqual(self.adapter.calls[0]["name"], "hello.bin")


if __name__ == "__main__":
    unittest.main()
