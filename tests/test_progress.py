from __future__ import annotations

import io
import unittest
from contextlib import redirect_stdout

from fileever import progress
from fileever.progress import UploadProgress, echo, set_quiet


class QuietTests(unittest.TestCase):
    def tearDown(self):
        set_quiet(False)

    def test_quiet_suppresses_everything(self):
        set_quiet(True)
        out = io.StringIO()
        with redirect_stdout(out):
            echo("hello")
            prog = UploadProgress("t", stream=out)
            prog.update("start", 0, 3)
            prog.update("part", 3, 3)
            prog.close()
        self.assertEqual(out.getvalue(), "")

    def test_echo_prints_when_not_quiet(self):
        set_quiet(False)
        out = io.StringIO()
        with redirect_stdout(out):
            echo("line-1")
        self.assertIn("line-1", out.getvalue())


class NonTtyProgressTests(unittest.TestCase):
    """Non-TTY (GitHub Actions) mode: periodic status lines + final summary."""

    def _run(self, updates):
        out = io.StringIO()
        prog = UploadProgress("test.bin", stream=out)
        prog.set_totals(0, 3 * 1024 * 1024)
        with redirect_stdout(out):
            for phase, done, total in updates:
                prog._last_line = 0.0  # bypass the 30 s gate between steps
                prog.update(phase, done, total)
            prog.close()
        return out.getvalue()

    def test_lines_show_parts_and_summary(self):
        text = self._run([("start", 0, 3), ("part", 1, 3), ("part", 3, 3)])
        self.assertIn("part 1/3", text)
        self.assertIn("done 3/3 parts", text)
        self.assertIn("MiB/s", text)
        self.assertIn("test.bin", text)

    def test_resume_starts_at_done_parts(self):
        text = self._run([("start", 2, 3), ("part", 3, 3)])
        self.assertIn("part 3/3", text)
        self.assertIn("done 3/3 parts", text)

    def test_zero_parts_preparing(self):
        text = self._run([("start", 0, 0)])
        self.assertIn("preparing", text)


class TtyProgressTests(unittest.TestCase):
    def _run_tty(self, updates, total_bytes):
        class FakeTty(io.StringIO):
            def isatty(self):
                return True

        out = FakeTty()
        prog = UploadProgress("t.bin", stream=out)
        prog.set_totals(0, total_bytes)
        with redirect_stdout(out):
            for phase, done, total in updates:
                prog._last_line = 0.0
                prog.update(phase, done, total)
            prog.close()
        return out.getvalue()

    def test_carriage_return_single_line(self):
        text = self._run_tty([("start", 0, 2), ("part", 1, 2)], 2 * 1024 * 1024)
        self.assertIn("\r", text)
        self.assertTrue(text.endswith("\n"))
        self.assertIn("done 1/2 parts", text)

    def test_failure_still_prints_summary(self):
        text = self._run_tty([("start", 0, 5), ("part", 2, 5)], 5 * 1024 * 1024)
        self.assertIn("done 2/5 parts", text)


if __name__ == "__main__":
    unittest.main()
