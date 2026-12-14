from __future__ import annotations

import json
import os
import tempfile
import unittest
from datetime import datetime, timezone

from fileever.util import (
    add_days,
    atomic_write_json,
    chunk_ranges,
    human_size,
    is_due,
    iso,
    parse_iso,
    parallel_map,
    safe_name,
    sample_hash,
)


class UtilTests(unittest.TestCase):
    def test_chunk_ranges(self):
        self.assertEqual(chunk_ranges(0, 10), [])
        self.assertEqual(chunk_ranges(5, 10), [(0, 5)])
        self.assertEqual(chunk_ranges(25, 10), [(0, 10), (10, 10), (20, 5)])

    def test_human_size(self):
        self.assertEqual(human_size(None), "N/A")
        self.assertEqual(human_size(512), "512 B")
        self.assertEqual(human_size(2048), "2.0 KB")
        self.assertEqual(human_size(5 * 1024**3), "5.0 GB")

    def test_iso_roundtrip(self):
        now = datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone.utc)
        self.assertEqual(iso(now), "2026-01-02T03:04:05Z")
        self.assertEqual(parse_iso(iso(now)), now)
        self.assertIsNone(parse_iso("garbage"))
        self.assertIsNone(parse_iso(None))
        self.assertIsNone(add_days(None, 3))
        self.assertEqual(add_days("2026-01-01T00:00:00Z", 10), "2026-01-11T00:00:00Z")

    def test_is_due(self):
        self.assertTrue(is_due(None))
        self.assertTrue(is_due("2000-01-01T00:00:00Z"))
        self.assertFalse(is_due("2999-01-01T00:00:00Z"))
        self.assertTrue(is_due("garbage"))

    def test_safe_name(self):
        self.assertEqual(safe_name("a/b/c.txt"), "c.txt")
        self.assertEqual(safe_name('bad<>:"|?*name'), "badname")
        self.assertEqual(safe_name("   "), "unnamed.bin")

    def test_sample_hash(self):
        self.assertEqual(sample_hash(b"abc", b"def"), sample_hash(b"abc", b"def"))
        self.assertNotEqual(sample_hash(b"abc", b"def"), sample_hash(b"abc", b"deg"))

    def test_parallel_map_preserves_order(self):
        self.assertEqual(parallel_map(lambda x: x * 2, [1, 2, 3], workers=2), [2, 4, 6])
        self.assertEqual(parallel_map(lambda x: x * 2, [1, 2, 3], workers=1), [2, 4, 6])

    def test_atomic_write_json(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "sub", "x.json")
            atomic_write_json(path, {"a": 1})
            with open(path, encoding="utf-8") as f:
                self.assertEqual(json.load(f), {"a": 1})
            self.assertFalse(os.path.exists(path + ".tmp"))


if __name__ == "__main__":
    unittest.main()
