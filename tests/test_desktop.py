import tempfile
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

from fileever import desktop
from fileever.config import Config
from fileever.hosts.base import UploadResult
from fileever.ledger import Ledger
from fileever.models import OK, UNKNOWN


class DesktopTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.src = self.root / "example.bin"
        self.src.write_bytes(b"sample")
        self.remote = self.root / "cloud"
        self.remote.mkdir()
        self.events = []
        self.calls = []
        self.fail = None

        @contextmanager
        def checkout(repo):
            import shutil
            with tempfile.TemporaryDirectory() as temp:
                self.clone = Path(temp)
                shutil.copytree(self.remote, self.clone, dirs_exist_ok=True)
                yield self.clone

        def git(folder, op, *args):
            import shutil
            self.calls.append((op, *args))
            if op == self.fail:
                raise RuntimeError(op)
            if op == "push":
                shutil.copytree(folder, self.remote, dirs_exist_ok=True)

        self.enterContext(patch("fileever.desktop.checkout", checkout))
        self.enterContext(patch("fileever.desktop.git", git))
        self.enterContext(patch("fileever.desktop.load_config", return_value=Config({})))
        adapter = self.enterContext(patch("fileever.service.get_adapter")).return_value
        self.upload = adapter.upload
        self.upload.return_value = UploadResult("seed", "https://example.org/seed", 6)
        self.status = OK

        def check(service, record, copy):
            copy.status = self.status
            return copy
        self.enterContext(patch("fileever.service.FileEverService.check_copy", check))

    def send(self, *paths):
        desktop.upload("owner/files", paths or [self.src], lambda *e: self.events.append(e), home=self.root)

    def test_destination(self):
        self.assertEqual(desktop.repository("https://github.com/me/files.git"), "me/files")
        for name in ("wzwtt/FileEver", "me/..", "../files", "me/f?x", "file:///abc", "a/b/c", "x@github.com/me/files"):
            with self.assertRaises(ValueError):
                desktop.repository(name)

    def test_two_windows_cannot_modify_the_same_pending_upload(self):
        with desktop.upload_lock(self.root), self.assertRaises(RuntimeError):
            self.send()
        self.send()
        self.upload.assert_called_once()

    def test_one_signature_for_verified_files_only(self):
        other = self.root / "other.txt"
        other.write_bytes(b"second")
        self.send(self.src, self.root / "missing", other)
        self.assertEqual(self.upload.call_count, 2)
        self.assertEqual(len(Ledger(self.remote).all()), 2)
        self.assertEqual([c[0] for c in self.calls], ["add", "commit", "push"])
        self.assertEqual(self.calls[1][1], "-S")
        self.assertEqual(self.calls[2], ("push", "origin", "HEAD:data"))
        self.assertEqual(self.calls[0][1:3], ("--", "manifest.json"))
        self.assertTrue(all(p.startswith("files/") and p.endswith(".json") for p in self.calls[0][3:]))
        self.assertEqual(sum(e[0] == "failed" for e in self.events), 1)

    def test_retry_after_git_failure_never_uploads_again(self):
        for op in ("commit", "push"):
            self.fail = op
            with self.assertRaisesRegex(RuntimeError, op):
                self.send()
            self.assertEqual(Ledger(self.remote).all(), [])
            self.assertFalse(any(e[0] == "result" and e[2] == "已推送" for e in self.events))
        self.fail = None
        self.send()
        self.send()
        self.upload.assert_called_once()
        self.assertEqual(self.events[-1][2], "账本已有")
        self.assertEqual(len(Ledger(self.remote).all()), 1)

    def test_unverified_seed_stays_private_until_retry(self):
        self.status = UNKNOWN
        self.send()
        self.assertFalse(self.calls)
        self.status = OK
        self.send()
        self.upload.assert_called_once()
        self.assertEqual(self.events[-1][2], "已推送")

    def test_same_content_is_published_once(self):
        other = self.root / "another.txt"
        other.write_bytes(self.src.read_bytes())
        self.send(self.src, other)
        self.upload.assert_called_once()
        self.assertEqual(len(Ledger(self.remote).all()), 1)

    def test_concurrent_remote_change_takes_precedence(self):
        self.fail = "push"
        with self.assertRaises(RuntimeError):
            self.send()
        ledger = Ledger(self.remote)
        record = next(e[-1] for e in self.events if e[0] == "result")
        record.copies[0].id = "newer"
        ledger.save(record)
        self.fail = None
        self.send()
        self.assertEqual(self.events[-1][-1].copies[0].id, "newer")
        self.upload.assert_called_once()
