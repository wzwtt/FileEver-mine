from __future__ import annotations

import concurrent.futures
import gc
import hashlib
import json
import os
import random
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, TypeVar

T = TypeVar("T")
R = TypeVar("R")


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def iso(dt: datetime | None = None) -> str:
    return (dt or utcnow()).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def parse_iso(value: str | None) -> datetime | None:
    if not value:
        return None
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def add_days(value: str | datetime | None, days: int) -> str | None:
    if value is None:
        return None
    dt = parse_iso(value) if isinstance(value, str) else value
    if dt is None:
        return None
    return iso(dt + timedelta(days=days))


def is_due(value: str | None, now: datetime | None = None) -> bool:
    if not value:
        return True
    dt = parse_iso(value)
    if dt is None:
        return True
    return dt <= (now or utcnow())


def sha256_file(path: str | Path, chunk_size: int = 1024 * 1024) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            chunk = f.read(chunk_size)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def sample_hash(first: bytes, last: bytes) -> str:
    h = hashlib.sha256()
    h.update(first)
    h.update(b"\x00fileever-sample\x00")
    h.update(last)
    return h.hexdigest()


def local_sample(path: str | Path, size: int, window: int = 65536) -> tuple[bytes, bytes]:
    with open(path, "rb") as f:
        first = f.read(min(window, size))
        if size > window:
            f.seek(max(0, size - window))
            last = f.read(window)
        else:
            last = b""
    return first, last


def file_sample_hash(path: str | Path, size: int, window: int = 65536) -> str:
    first, last = local_sample(path, size, window)
    return sample_hash(first, last)


def human_size(size: int | None) -> str:
    if size is None:
        return "N/A"
    value = float(size)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if value < 1024 or unit == "TB":
            return f"{value:.1f} {unit}" if unit != "B" else f"{int(value)} B"
        value /= 1024
    return f"{value:.1f} TB"


def atomic_write_json(path: str | Path, data: Any) -> None:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_suffix(target.suffix + ".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)
        f.write("\n")
    os.replace(tmp, target)


def read_json(path: str | Path, default: Any = None) -> Any:
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return default


def backoff(attempt: int, base: float = 1.0, cap: float = 30.0) -> float:
    wait = min(cap, base * (2 ** max(0, attempt - 1)))
    return wait + random.uniform(0.1, 0.6)


def retry_call(
    fn: Callable[[], R],
    *,
    attempts: int = 3,
    base_delay: float = 1.0,
    retry_on: tuple[type[BaseException], ...] = (Exception,),
    on_retry: Callable[[int, BaseException], None] | None = None,
) -> R:
    last: BaseException | None = None
    for attempt in range(1, attempts + 1):
        try:
            return fn()
        except retry_on as exc:  # type: ignore[misc]
            last = exc
            if attempt >= attempts:
                break
            if on_retry:
                on_retry(attempt, exc)
            time.sleep(backoff(attempt, base_delay))
    assert last is not None
    raise last


def parallel_map(
    fn: Callable[[T], R],
    items: Iterable[T],
    workers: int = 1,
    *,
    item_bytes: int = 0,
) -> list[R]:
    items = list(items)
    # HTTP request/response cycles can retain large byte buffers long after
    # a PUT completes. Python's default collection threshold counts objects,
    # not bytes. Bound the uncollected volume between parts.
    period = max(1, (512 * 1024**2) // item_bytes) if item_bytes else 0
    def collect(completed):
        if period and completed % period == 0:
            gc.collect()

    if workers <= 1 or len(items) <= 1:
        result = []
        for item in items:
            result.append(fn(item))
            collect(len(result))
        return result
    results: list[R | None] = [None] * len(items)
    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
        # Bound work in flight. A failed part must not leave hundreds of
        # unnecessary downloads queued while the executor shuts down.
        remaining = iter(enumerate(items))
        pending = {}
        completed = 0
        while True:
            while len(pending) < workers:
                job = next(remaining, None)
                if job is None:
                    break
                idx, item = job
                pending[pool.submit(fn, item)] = idx
            if not pending:
                break
            done, _ = concurrent.futures.wait(pending, return_when=concurrent.futures.FIRST_COMPLETED)
            for future in done:
                results[pending.pop(future)] = future.result()
                completed += 1
                collect(completed)
    return [r for r in results if r is not None]  # type: ignore[list-item]


def safe_name(name: str) -> str:
    name = name.replace("\\", "/").split("/")[-1].strip()
    name = "".join(ch for ch in name if ch >= " " and ch not in '<>:"|?*')
    return name or "unnamed.bin"


def chunk_ranges(size: int, part_size: int) -> list[tuple[int, int]]:
    """Return (offset, length) pairs covering [0, size)."""
    if size <= 0:
        return []
    out: list[tuple[int, int]] = []
    offset = 0
    while offset < size:
        length = min(part_size, size - offset)
        out.append((offset, length))
        offset += length
    return out
