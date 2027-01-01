from __future__ import annotations

import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Protocol

import httpx

from ..errors import FileEverError, SourceReadError, Transient
from ..http import read_range_retry
from ..util import chunk_ranges, parallel_map


class Source(Protocol):
    size: int

    def read(self, start: int, length: int) -> bytes: ...


class LocalSource:
    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.size = self.path.stat().st_size

    def read(self, start: int, length: int) -> bytes:
        # Open per read so parallel part uploads never share a file offset.
        with open(self.path, "rb") as f:
            f.seek(start)
            return f.read(length)


class HttpSource:
    window = 64 * 1024**2
    def __init__(
        self,
        client: httpx.Client,
        url: str,
        size: int,
        headers: dict[str, str] | None = None,
        workers: int = 1,
    ):
        self.client = client
        self.url = url
        self.size = size
        self.headers = headers or {}
        self.workers = workers

    def _fetch(self, start, length):
        try:
            return read_range_retry(self.client, self.url, start, start + length - 1, self.headers)
        except (FileEverError, httpx.TransportError) as exc:
            # Split only failed byte ranges. Never change destination part numbering.
            if isinstance(exc, (Transient, httpx.TransportError)) and length > 8 * 1024**2:
                half = length // 2
                return self._fetch(start, half) + self._fetch(start + half, length - half)
            code = re.search(r"HTTP [1-5]\d\d", str(exc))
            raise SourceReadError(code[0] if code else type(exc).__name__) from exc

    def read(self, start: int, length: int) -> bytes:
        if length <= 0:
            return b""
        if length > 4 * self.window and self.workers > 1:
            # A 1 GiB VikingFile PUT must remain one part, but individual
            # source ranges can be retried independently and read in parallel.
            def fetch(span):
                offset, count = span
                return self._fetch(start + offset, count)
            return b"".join(parallel_map(fetch, chunk_ranges(length, self.window), min(6, self.workers)))
        return self._fetch(start, length)


@dataclass
class UploadResult:
    id: str
    url: str
    size: int


class HostAdapter:
    name = "base"

    def __init__(self, config):
        self.config = config
        self.cfg = config.host(self.name)
        self.timeout = config.timeout
        self.proxy = config.proxy()

    def upload(
        self,
        source: Source,
        name: str,
        size: int,
        cursor: dict | None = None,
        on_progress: Callable[[dict], None] | None = None,
        progress_cb: Callable[[str, int, int], None] | None = None,
    ) -> UploadResult:
        """Upload ``source`` in parts.

        ``cursor`` is a previously persisted resume state (``Copy.part_cursor``);
        when it matches this transfer, already-completed parts are skipped.
        ``on_progress`` is called with a snapshot of the resume state after each
        part completes so the caller can persist it for cross-job resume.
        ``progress_cb`` receives ``(phase, done_parts, total_parts)`` with
        phase ``"start"`` once the session is known and ``"part"`` after each
        completed part, for display purposes.
        """
        raise NotImplementedError

    def mint(self, browser, file_id: str):
        return browser.mint(self.name, file_id)


def snapshot_state(state: dict) -> dict:
    """Deep-enough copy of a resume state, safe to hand to a progress callback."""
    out: dict = {}
    for key, value in state.items():
        if isinstance(value, list):
            out[key] = list(value)
        elif isinstance(value, dict):
            out[key] = dict(value)
        else:
            out[key] = value
    return out


def valid_cursor(
    cursor: dict | None,
    *,
    part_size: int,
    part_count: int,
    mode: str | None = None,
) -> dict | None:
    """Return the cursor when it matches this transfer, else None (start fresh).

    A cursor from a different part size or part count can only belong to an
    older/abandoned attempt; resuming it would corrupt the file.
    """
    if not isinstance(cursor, dict) or cursor.get("v") != 1:
        return None
    if mode is not None and cursor.get("mode") != mode:
        return None
    try:
        if int(cursor.get("part_size") or 0) != part_size:
            return None
        if int(cursor.get("part_count") or 0) != part_count:
            return None
    except (TypeError, ValueError):
        return None
    return cursor
