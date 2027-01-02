from __future__ import annotations

import os
from datetime import datetime
from typing import Iterable

from .models import FileRecord, Copy, OK, PRESENT, LOST, MISSING, UNKNOWN, REPAIR_FAILED
from .util import is_due


def checkable(record: FileRecord, copy: Copy) -> bool:
    return bool(record.active(copy) and copy.id and copy.status in (OK, PRESENT, UNKNOWN, REPAIR_FAILED))


def terminal_loss(record: FileRecord) -> bool:
    active = [c for c in record.copies if record.active(c)]
    return any(c.status == MISSING for c in active) and all(
        c.status in (MISSING, LOST) and not c.pending_id for c in active)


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
            if checkable(record, copy) and is_due(copy.next_check, now):
                items.append((record, copy))
    items.sort(key=lambda pair: (pair[1].next_check or "", pair[0].key))
    return items


def files_needing_repair(records: Iterable[FileRecord]) -> list[FileRecord]:
    return [r for r in records if r.needs_repair]


def plan_batches(keys: Iterable[str], batch_size: int = 20, *, isolated=()) -> list[list[str]]:
    isolated = set(isolated)
    singles, shared = [], []
    for key in keys:
        (singles if key in isolated else shared).append(key)
    if batch_size <= 0:
        batch_size = 20
    return [[key] for key in singles] + [shared[i:i + batch_size] for i in range(0, len(shared), batch_size)]


def can_upload(copy: Copy | None, now: datetime | None = None) -> bool:
    if copy is None:
        return True
    if copy.status in ("superseded", OK) or copy.pending_id:
        return False
    if (copy.status == REPAIR_FAILED and not copy.id
            and os.environ.get("FILEEVER_RETRY_FAILED") == "1"):
        return True
    if copy.status == LOST:
        return True  # Only scheduled once a verified seed is available again.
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
        checks = any(c.host in targets and (
            (checkable(record, c) and is_due(c.next_check, now)) or
            (record.readable(c) and c.pending_id and is_due(c.next_refresh, now))
        ) for c in record.copies)
        repair = record.needs_repair_at(now) and record.ok_count and any(
            can_upload(record.copy_for(h, slot), now) for h, slot in record.slots(targets, now))
        terminal = terminal_loss(record)
        if checks or repair or terminal:
            due.append((min(record.ok_count, 2), record.updated_at, record.key))
    return [key for _, _, key in sorted(due)]
