from __future__ import annotations

import tempfile
import unittest

from fileever.browser import BrowserMinter, _size_to_bytes
from fileever.cli import _parse_link, build_parser
from fileever.config import Config


class ParseLinkTests(unittest.TestCase):
    def test_buzzheavier(self):
        self.assertEqual(_parse_link("https://buzzheavier.com/abc12345", None), ("buzzheavier", "abc12345"))
        self.assertEqual(_parse_link("https://bzzhr.to/abcdefgh", None), ("buzzheavier", "abcdefgh"))

    def test_zerofs(self):
        self.assertEqual(_parse_link("https://zerofs.link/f/xyz123", None), ("zerofs", "xyz123"))

    def test_vikingfile(self):
        self.assertEqual(_parse_link("https://vikingfile.com/f/abc123", None), ("vikingfile", "abc123"))

    def test_link_with_noise(self):
        line = "file: https://buzzheavier.com/abc12345 (mirror)"
        self.assertEqual(_parse_link(line, None), ("buzzheavier", "abc12345"))

    def test_bare_id_with_default_host(self):
        self.assertEqual(_parse_link("abc12345", "buzzheavier"), ("buzzheavier", "abc12345"))

    def test_garbage(self):
        self.assertEqual(_parse_link("not a link at all !!", None), (None, None))
        self.assertEqual(_parse_link("", None), (None, None))


class ParserTests(unittest.TestCase):
    def test_add_defaults(self):
        args = build_parser().parse_args(["add", "x.bin", "--json"])
        self.assertEqual(args.command, "add")
        self.assertTrue(args.json)
        self.assertFalse(args.no_verify)

    def test_mint(self):
        args = build_parser().parse_args(["mint", "zerofs", "abc"])
        self.assertEqual((args.host, args.file_id), ("zerofs", "abc"))

    def test_sync_batch_file(self):
        args = build_parser().parse_args(["sync", "--batch-file", "b.json", "--limit", "5"])
        self.assertEqual(args.batch_file, "b.json")
        self.assertEqual(args.limit, 5)


class BrowserUnitTests(unittest.TestCase):
    def test_channel_property_before_start(self):
        # Regression: used to recurse infinitely when _channel_used was None.
        with tempfile.TemporaryDirectory() as tmp:
            config = Config({"data_dir": tmp, "browser": {"channel": "chrome"}})
            minter = BrowserMinter(config)
            self.assertEqual(minter.channel, "chrome")

    def test_size_to_bytes(self):
        self.assertEqual(_size_to_bytes("1.5 KB"), 1536)
        self.assertEqual(_size_to_bytes("2 MB"), 2 * 1024**2)
        self.assertIsNone(_size_to_bytes("n/a"))

    def test_looks_like_cdn(self):
        self.assertTrue(BrowserMinter._looks_like_cdn("https://buzzheavier.com/d/abc/file.bin"))
        self.assertFalse(BrowserMinter._looks_like_cdn("https://example.com/x"))


if __name__ == "__main__":
    unittest.main()
