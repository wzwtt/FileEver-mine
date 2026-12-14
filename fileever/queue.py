from __future__ import annotations

from datetime import datetime
from typing import Iterable

from .models import FileRecord, Copy, OK, MISSING, UNKNOWN, REPAIR_FAILED
from .util import is_due, utcnow


def copy_is_due(copy: Copy, now: datetime | None = None) -> bool:
    if copy.status in (MISSING, REPAIR_FAILED):
        return True
    if copy.status == UNKNOWN:
        return True
    return is_due(copy.next_check, now)


def due_copies(
    records: Iterable[FileRecord],
    host: str | None = None,
    now: datetime | None = None,
) -> list[tuple[FileRecord, Copy]]:
    items: list[tuple[FileRecord, Copy]] = []
    for record in records:
        for copy in record.copies:
            if host and copy.host != host:
                continue
            if copy.status in ("superseded", "lost"):
                continue
            if copy_is_due(copy, now):
                items.append((record, copy))
    items.sort(key=lambda pair: (
        0 if pair[1].status == MISSING else 1,
        pair[1].next_check or "",
        pair[0].key,
    ))
    return items


def due_refreshes(
    records: Iterable[FileRecord],
    host: str | None = None,
    now: datetime | None = None,
) -> list[tuple[FileRecord, Copy]]:
    items: list[tuple[FileRecord, Copy]] = []
    for record in records:
        for copy in record.copies:
            if host and copy.host != host:
                continue
            if copy.status != OK:
                continue
            if copy.next_refresh and is_due(copy.next_refresh, now):
                items.append((record, copy))
    return items


def files_needing_repair(records: Iterable[FileRecord]) -> list[FileRecord]:
    return [r for r in records if r.needs_repair]


def plan_batches(keys: Iterable[str], batch_size: int = 20) -> list[list[str]]:
    keys = list(keys)
    if batch_size <= 0:
        batch_size = 20
    return [keys[i:i + batch_size] for i in range(0, len(keys), batch_size)]


def due_keys(
    records: Iterable[FileRecord],
    host: str | None = None,
    now: datetime | None = None,
) -> list[str]:
    """Unique file keys with at least one due copy, missing copy, or repair need."""
    seen: set[str] = set()
    keys: list[str] = []
    for record, _ in due_copies(records, host=host, now=now):
        if record.key not in seen:
            seen.add(record.key)
            keys.append(record.key)
    for record, _ in due_refreshes(records, host=host, now=now):
        if record.key not in seen:
            seen.add(record.key)
            keys.append(record.key)
    for record in records:
        if record.needs_repair and record.key not in seen:
            seen.add(record.key)
            keys.append(record.key)
    return keys
