from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest import mock

from fileever.anon import (
    is_redacted,
    ledger_name,
    redact,
    sample_matches,
    tag_sample,
    upload_pseudonym,
)
from fileever.ledger import Ledger
from fileever.models import FileRecord
from fileever.util import sample_hash

ENV = {"FILEEVER_NAME_KEY": "unit-test-key"}


class AnonUnitTests(unittest.TestCase):
    def test_no_key_passthrough(self):
        with mock.patch.dict("os.environ", {"FILEEVER_NAME_KEY": ""}):
            self.assertEqual(ledger_name("secret.bin"), "secret.bin")
            self.assertEqual(redact("secret.bin"), "secret.bin")

    @mock.patch.dict("os.environ", ENV)
    def test_deterministic_pseudonym(self):
        first = ledger_name("secret.bin")
        second = ledger_name("secret.bin")
        self.assertEqual(first, second)
        self.assertTrue(first.startswith("anon:"))
        self.assertNotEqual(first, ledger_name("other.bin"))
        self.assertEqual(len(first), len("anon:") + 16)

    @mock.patch.dict("os.environ", ENV)
    def test_idempotent_for_pseudonyms(self):
        pseudonym = ledger_name("secret.bin")
        self.assertEqual(ledger_name(pseudonym), pseudonym)
        self.assertTrue(is_redacted(pseudonym))
        self.assertFalse(is_redacted("plain.bin"))

    @mock.patch.dict("os.environ", ENV)
    def test_empty_and_none(self):
        self.assertEqual(ledger_name(None), "")
        self.assertEqual(ledger_name(""), "")


class SampleTagTests(unittest.TestCase):
    first, last = b"A" * 16, b"B" * 16

    def test_plain_without_key(self):
        with mock.patch.dict("os.environ", {"FILEEVER_NAME_KEY": ""}):
            self.assertEqual(tag_sample(self.first, self.last), sample_hash(self.first, self.last))
            self.assertTrue(sample_matches(tag_sample(self.first, self.last), self.first, self.last))

    @mock.patch.dict("os.environ", ENV)
    def test_keyed_tag(self):
        tagged = tag_sample(self.first, self.last)
        self.assertTrue(tagged.startswith("v2:"))
        self.assertNotEqual(tagged, sample_hash(self.first, self.last))
        self.assertEqual(tagged, tag_sample(self.first, self.last))  # deterministic
        self.assertTrue(sample_matches(tagged, self.first, self.last))
        self.assertFalse(sample_matches(tagged, b"X" * 16, self.last))
        self.assertFalse(sample_matches(None, self.first, self.last))
        self.assertFalse(sample_matches("junk", self.first, self.last))

    def test_keyed_tag_unverifiable_without_key(self):
        with mock.patch.dict("os.environ", ENV):
            tagged = tag_sample(self.first, self.last)
        with mock.patch.dict("os.environ", {"FILEEVER_NAME_KEY": ""}):
            self.assertFalse(sample_matches(tagged, self.first, self.last))

    def test_legacy_plain_still_matches(self):
        legacy = sample_hash(self.first, self.last)
        self.assertTrue(sample_matches(legacy, self.first, self.last))
        with mock.patch.dict("os.environ", ENV):
            self.assertTrue(sample_matches(legacy, self.first, self.last))


class UploadPseudonymTests(unittest.TestCase):
    @mock.patch.dict("os.environ", ENV)
    def test_keyed_pseudonym(self):
        pseudonym = upload_pseudonym("movie 2024.mkv")
        self.assertRegex(pseudonym, r"^anon-[0-9a-f]{16}\.mkv$")
        self.assertEqual(pseudonym, upload_pseudonym("movie 2024.mkv"))
        self.assertNotEqual(pseudonym, upload_pseudonym("other.mkv"))

    @mock.patch.dict("os.environ", ENV)
    def test_redacted_input_stable(self):
        # Later runs only know the ledger pseudonym (no extension); the digest
        # core must stay the same so copies map to the same file.
        pseudonym = upload_pseudonym("movie.mkv")
        core = pseudonym.removeprefix("anon-").removesuffix(".mkv")
        again = upload_pseudonym(f"anon:{core}")
        self.assertTrue(again.startswith(f"anon-{core}"))

    def test_no_key_still_hides_name(self):
        with mock.patch.dict("os.environ", {"FILEEVER_NAME_KEY": ""}):
            pseudonym = upload_pseudonym("movie.mkv")
            self.assertRegex(pseudonym, r"^anon-[0-9a-f]{16}\.mkv$")
            self.assertNotIn("movie", pseudonym)
            self.assertEqual(upload_pseudonym(None), upload_pseudonym(None))
            self.assertTrue(upload_pseudonym(None).endswith(".bin"))


class AnonLedgerTests(unittest.TestCase):
    @mock.patch.dict("os.environ", ENV)
    def test_sha256_and_url_withheld_on_disk(self):
        from fileever.models import Copy

        record = FileRecord(key="f_priv", name="secret.bin", size=1)
        record.sha256 = "a" * 64
        record.upsert_copy(Copy(host="buzzheavier", id="x", url="https://buzzheavier.com/x"))
        data = record.to_dict()
        self.assertIsNone(data["sha256"])
        self.assertEqual(data["copies"][0]["url"], "")
        # In-memory values are untouched (needed for uploads this run).
        self.assertEqual(record.sha256, "a" * 64)
        self.assertEqual(record.copies[0].url, "https://buzzheavier.com/x")

    def test_sha256_and_url_kept_without_key(self):
        from fileever.models import Copy

        with mock.patch.dict("os.environ", {"FILEEVER_NAME_KEY": ""}):
            record = FileRecord(key="f_pub", name="s.bin", size=1)
            record.sha256 = "a" * 64
            record.upsert_copy(Copy(host="buzzheavier", id="x", url="https://buzzheavier.com/x"))
            data = record.to_dict()
            self.assertEqual(data["sha256"], "a" * 64)
            self.assertEqual(data["copies"][0]["url"], "https://buzzheavier.com/x")

    @mock.patch.dict("os.environ", ENV)
    def test_key_derivation_keyed(self):
        from fileever.ledger import Ledger

        ledger = Ledger(Path(tempfile.mkdtemp()))
        digest = "b" * 64
        keyed = ledger.new_key(digest)
        self.assertEqual(keyed, ledger.new_key(digest))
        self.assertNotEqual(keyed, "f_" + digest[:16])
        self.assertRegex(keyed, r"^f_[0-9a-f]{16}$")

    def test_key_derivation_plain(self):
        from fileever.ledger import Ledger

        with mock.patch.dict("os.environ", {"FILEEVER_NAME_KEY": ""}):
            ledger = Ledger(Path(tempfile.mkdtemp()))
            digest = "b" * 64
            self.assertEqual(ledger.new_key(digest), "f_" + digest[:16])
    def _ledger(self, tmp: str) -> Ledger:
        ledger = Ledger(Path(tmp) / "data")
        ledger.ensure()
        return ledger

    @mock.patch.dict("os.environ", ENV)
    def test_record_serializes_pseudonym(self):
        with tempfile.TemporaryDirectory() as tmp:
            ledger = self._ledger(tmp)
            record = FileRecord(key="f_anon", name="secret.bin", size=1)
            # plain_name mirrors the in-memory plaintext; to_dict must redact it.
            record.plain_name = record.name
            data = record.to_dict()
            self.assertTrue(data["name"].startswith("anon:"))
            ledger.save(record)
            loaded = ledger.load("f_anon")
            assert loaded is not None
            self.assertTrue(loaded.name.startswith("anon:"))
            self.assertIsNone(loaded.plain_name)

    @mock.patch.dict("os.environ", ENV)
    def test_manifest_redacted(self):
        with tempfile.TemporaryDirectory() as tmp:
            ledger = self._ledger(tmp)
            record = FileRecord(key="f_anon", name="secret.bin", size=1)
            ledger.save(record)
            manifest = ledger.rebuild_manifest()
            self.assertTrue(manifest["files"][0]["name"].startswith("anon:"))

    def test_plaintext_without_key(self):
        with mock.patch.dict("os.environ", {"FILEEVER_NAME_KEY": ""}):
            with tempfile.TemporaryDirectory() as tmp:
                ledger = self._ledger(tmp)
                record = FileRecord(key="f_plain", name="secret.bin", size=1)
                ledger.save(record)
                loaded = ledger.load("f_plain")
                assert loaded is not None
                self.assertEqual(loaded.name, "secret.bin")

    @mock.patch.dict("os.environ", ENV)
    def test_pseudonym_survives_reload_without_churn(self):
        """A saved pseudonym re-saved under the same key stays byte-identical."""
        with tempfile.TemporaryDirectory() as tmp:
            ledger = self._ledger(tmp)
            record = FileRecord(key="f_churn", name="secret.bin", size=1)
            ledger.save(record)
            first = ledger.load("f_churn")
            assert first is not None
            first_data = first.to_dict()
            ledger.save(first)
            second = ledger.load("f_churn")
            assert second is not None
            self.assertEqual(first_data["name"], second.to_dict()["name"])


if __name__ == "__main__":
    unittest.main()
