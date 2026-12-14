"""Lightweight progress reporting: part-level speed and ETA, no dependencies.

Two output modes:

- TTY (interactive): a single self-overwriting status line, refreshed by a
  daemon ticker so long parts still show liveness.
- Non-TTY (GitHub Actions logs): a status line at most every ~30 s plus a
  final summary line — ``\\r`` overwriting would corrupt CI logs.

All output is suppressed when quiet (``--json``) so machine-readable output
stays clean. Labels are pseudonymized at the call site (see fileever/anon.py).
"""

from __future__ import annotations

import sys
import threading
import time

_TTY_INTERVAL = 2.0     # TTY refresh cadence
_LINE_INTERVAL = 30.0   # non-TTY status line cadence
_MAX_WIDTH = 150

_print_lock = threading.Lock()
_quiet = False


def set_quiet(value: bool) -> None:
    global _quiet
    _quiet = bool(value)


def is_quiet() -> bool:
    return _quiet


def echo(message: str) -> None:
    """Print one informational line unless quiet (--json) mode is on."""
    if _quiet:
        return
    with _print_lock:
        print(message, flush=True)


def _mib(nbytes: float) -> str:
    return f"{nbytes / 1048576:,.1f} MiB"


class UploadProgress:
    """Track part uploads for one host/file and render progress.

    ``update(phase, done_parts, total_parts)`` is fed by the upload adapters:
    phase ``"start"`` right after the upload session is established (reports
    already-completed parts when resuming), phase ``"part"`` after each part.
    """

    def __init__(self, label: str, stream=None):
        self.label = label
        self.stream = stream or sys.stdout
        self._tty = bool(getattr(self.stream, "isatty", lambda: False)())
        self.total_parts = 0
        self.total_bytes = 0
        self.done_parts = 0
        self._started: float | None = None
        self._part_started: float | None = None
        self._last_line = 0.0
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def set_totals(self, total_parts: int, total_bytes: int) -> None:
        self.total_parts = total_parts
        self.total_bytes = total_bytes

    def update(self, phase: str, done_parts: int, total_parts: int) -> None:
        if _quiet:
            return
        now = time.monotonic()
        with self._print_lock():
            if self._started is None:
                self._started = now
            if total_parts:
                self.total_parts = total_parts
            if phase == "start":
                self.done_parts = max(self.done_parts, done_parts)
                self._part_started = now
            elif phase == "part" and done_parts > self.done_parts:
                self.done_parts = done_parts
                self._part_started = now
            if self._thread is None:
                self._thread = threading.Thread(target=self._ticker, daemon=True)
                self._thread.start()
        self._render()

    # internal ------------------------------------------------------------

    def _print_lock(self):
        return _print_lock

    def _ticker(self) -> None:
        while not self._stop.wait(_TTY_INTERVAL if self._tty else 1.0):
            self._render()

    def _stats(self) -> tuple[float, float, float, float | None]:
        now = time.monotonic()
        elapsed = max(0.001, now - (self._started or now))
        frac = (self.done_parts / self.total_parts) if self.total_parts else 0.0
        bytes_done = frac * self.total_bytes
        speed = bytes_done / elapsed
        eta = (elapsed / frac - elapsed) if frac > 0 else None
        return elapsed, bytes_done, speed, eta

    def _render(self, final: bool = False) -> None:
        if _quiet:
            return
        with _print_lock:
            now = time.monotonic()
            if not final and (now - self._last_line) < (_TTY_INTERVAL if self._tty else _LINE_INTERVAL):
                return
            self._last_line = now
            elapsed, bytes_done, speed, eta = self._stats()
            if final or (self.total_parts and self.done_parts >= self.total_parts):
                line = (
                    f"{self.label}: done {self.done_parts}/{self.total_parts} parts, "
                    f"{_mib(bytes_done)} in {elapsed:,.0f}s "
                    f"(avg {speed / 1048576:,.2f} MiB/s)"
                )
            elif self.total_parts == 0:
                line = f"{self.label}: preparing upload session..."
            else:
                current = min(self.done_parts + 1, self.total_parts)
                part_for = (
                    f", current part for {now - self._part_started:,.0f}s"
                    if self._part_started is not None else ""
                )
                eta_s = f", ETA {eta:,.0f}s" if eta is not None else ""
                line = (
                    f"{self.label}: part {current}/{self.total_parts}, "
                    f"{_mib(bytes_done)}/{_mib(self.total_bytes)} at "
                    f"{speed / 1048576:,.2f} MiB/s{eta_s}{part_for}"
                )
            line = line[:_MAX_WIDTH]
            if self._tty and not final:
                self.stream.write("\r" + line.ljust(_MAX_WIDTH - 32))
                self.stream.flush()
            else:
                print(line, flush=True)

    def close(self) -> None:
        """Stop the ticker and print the final summary (also on failure)."""
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=3.0)
        if self._started is not None:
            self._render(final=True)
