from __future__ import annotations

from datetime import datetime
from typing import Iterable

from .models import FileRecord, Copy, OK, PRESENT, MISSING, UNKNOWN, REPAIR_FAILED
from .util import is_due, utcnow


def copy_is_due(copy: Copy, now: datetime | None = None) -> bool:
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


def can_upload(copy: Copy | None, now: datetime | None = None) -> bool:
    if copy is None:
        return True
    if copy.status in ("lost", "superseded", OK) or copy.pending_id:
        return False
    return (not copy.id or copy.status == MISSING) and is_due(copy.next_check, now)


def due_keys(
    records: Iterable[FileRecord],
    host: str | None = None,
    now: datetime | None = None,
    enabled: Iterable[str] = ("buzzheavier", "zerofs", "vikingfile"),
) -> list[str]:
    targets = [h for h in enabled if not host or h == host]
    due = []
    for record in records:
        checks = [c for c in record.copies if c.host in targets and c.id
                  and (c.pending_id or c.status in (OK, PRESENT, UNKNOWN, REPAIR_FAILED))
                  and ((c.status != MISSING and is_due(c.next_check, now)) or
                       (record.readable(c) and (c.status == OK or c.pending_id) and c.next_refresh and is_due(c.next_refresh, now)))]
        repair = record.needs_repair and record.ok_count and any(
            can_upload(record.copy_for(h, slot), now) for h, slot in record.slots(targets))
        terminal = record.copies and all(c.status == MISSING and not c.pending_id for c in record.copies)
        if checks or repair or terminal:
            due.append((0 if terminal else 1, record.updated_at, record.key))
    return [key for _, _, key in sorted(due)]
