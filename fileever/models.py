from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from .config import DEFAULT_POLICY
from .util import add_days, is_due, iso

# Copy status values.
OK = "ok"
PRESENT = "present"
UNKNOWN = "unknown"
MISSING = "missing"
REPAIR_FAILED = "repair_failed"
SUPERSEDED = "superseded"
LOST = "lost"

STATUSES = {OK, PRESENT, UNKNOWN, MISSING, REPAIR_FAILED, SUPERSEDED, LOST}


@dataclass
class Copy:
    host: str
    id: str
    url: str = ""
    read_mode: str = "browser"  # browser | curl | api
    status: str = UNKNOWN
    size: int | None = None
    last_checked: str | None = None
    last_ok: str | None = None
    next_check: str | None = None
    next_refresh: str | None = None
    part_cursor: dict[str, Any] | None = None
    error: str | None = None
    fingerprint: str | None = None
    missing_hits: int = 0
    pending_id: str | None = None
    pending_hits: int = 0

    slot: int = 1

    @property
    def label(self) -> str:
        return self.host if self.slot == 1 else f"{self.host}#{self.slot}"

    def to_dict(self) -> dict[str, Any]:
        return {
            "host": self.host,
            "slot": self.slot,
            "id": self.id,
            "url": self.url,
            "read_mode": self.read_mode,
            "status": self.status,
            "size": self.size,
            "last_checked": self.last_checked,
            "last_ok": self.last_ok,
            "next_check": self.next_check,
            "next_refresh": self.next_refresh if self.pending_id else None,
            "error": self.error,
            "fingerprint": self.fingerprint,
            "missing_hits": self.missing_hits,
            "pending_id": self.pending_id,
            "pending_hits": self.pending_hits,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Copy":
        legacy_missing = data.get("status") == MISSING and "missing_hits" not in data
        return cls(
            slot=int(data.get("slot", 1)),
            host=str(data.get("host", "")),
            id=str(data.get("id", "")),
            url=str(data.get("url", "")),
            read_mode=str(data.get("read_mode", "browser")),
            # Legacy records do not distinguish HTTP 404 from 410.
            status=UNKNOWN if legacy_missing else str(data.get("status", UNKNOWN)),
            missing_hits=int(data.get("missing_hits", int(data.get("status") == MISSING))),
            pending_id=data.get("pending_id"),
            pending_hits=int(data.get("pending_hits", 0)),
            size=data.get("size"),
            last_checked=data.get("last_checked"),
            last_ok=data.get("last_ok"),
            next_check=None if legacy_missing else data.get("next_check"),
            next_refresh=data.get("next_refresh"),
            error=data.get("error"),
            fingerprint=data.get("fingerprint"),
        )


@dataclass
class FileRecord:
    key: str
    name: str
    size: int
    sha256: str | None = None
    sample_hash: str | None = None
    copies: list[Copy] = field(default_factory=list)
    created_at: str = field(default_factory=lambda: iso())
    updated_at: str = field(default_factory=lambda: iso())
    notes: str = ""
    policy: dict[str, str] = field(default_factory=lambda: DEFAULT_POLICY.copy())
    third_due: dict[str, str] = field(default_factory=dict)

    def configure(self, policy: dict[str, str]) -> None:
        if not policy:
            return
        for c in self.copies:
            if c.host not in policy or self.policy.get(c.host) == policy[c.host]:
                continue
            c.next_check = None
            if c.status in (OK, PRESENT):
                c.status = UNKNOWN
            if policy[c.host] == "write_only":
                c.next_refresh = None
        self.policy = dict(policy)
        self.schedule_thirds()

    def schedule_thirds(self):
        """Anchor once, when two distinct copies first pass verification."""
        for host, mode in self.policy.items():
            if mode != "read_write" or host in self.third_due or self.copy_for(host, 3):
                continue
            pair = [self.copy_for(host, n) for n in (1, 2)]
            if len({c.id for c in pair if c and c.status == OK and c.id}) == 2:
                # Pre-upgrade ledgers have last_ok, but no upload timestamp.
                anchor = max(c.last_ok or self.updated_at for c in pair)
                self.third_due[host] = add_days(anchor, 3)

    @property
    def waiting_thirds(self):
        return {h: date for h, date in self.third_due.items()
                if self.policy.get(h) == "read_write" and not self.copy_for(h, 3) and not is_due(date)}

    def slots(self, hosts, now=None):
        for host in dict.fromkeys(hosts):
            if host not in self.policy:
                continue
            yield host, 1
            if self.policy.get(host) == "read_write":
                yield host, 2
                if self.copy_for(host, 3) or (host in self.third_due and is_due(self.third_due[host], now)):
                    yield host, 3

    def active(self, c: Copy) -> bool:
        mode = self.policy.get(c.host)
        return mode is not None and (c.slot == 1 or (c.slot in (2, 3) and mode == "read_write"))

    def readable(self, c: Copy) -> bool:
        return self.active(c) and self.policy[c.host] == "read_write"

    @property
    def ok_copies(self) -> list[Copy]:
        unique = {(c.host, c.id): c for c in self.copies if c.status == OK and c.id and self.readable(c)}
        return list(unique.values())

    @property
    def quorum(self) -> int:
        """Derived readable target retained for ledger and CLI consumers."""
        return sum(self.policy[h] == "read_write" for h, _ in self.slots(self.policy))

    @property
    def ok_count(self) -> int:
        return len(self.ok_copies)

    @property
    def needs_repair(self) -> bool:
        return self.needs_repair_at()

    def needs_repair_at(self, now=None) -> bool:
        seen = set()
        for host, slot in self.slots(self.policy, now):
            c = self.copy_for(host, slot)
            if not c or not c.id or c.status != (OK if self.readable(c) else PRESENT):
                return True
            if (host, c.id) in seen:
                return True
            seen.add((host, c.id))
        return False

    @property
    def lost_triples(self):
        lost = []
        for host, mode in self.policy.items():
            if mode != "read_write":
                continue
            copies = [self.copy_for(host, slot) for slot in (1, 2, 3)]
            if len({c.id for c in copies if c and c.id and not c.pending_id
                    and c.status in (MISSING, LOST)}) == 3:
                lost.append(host)
        return lost

    @property
    def needs_manual_recovery(self):
        # Also protect the initial 72-hour window if both early links vanish.
        readable = [c for c in self.copies if self.readable(c) and c.id and c.status != SUPERSEDED]
        return bool(readable) and all(c.status in (MISSING, LOST) and not c.pending_id for c in readable)

    def copy_for(self, host: str, slot: int = 1) -> Copy | None:
        return next((c for c in self.copies if c.host == host and c.slot == slot), None)

    def upsert_copy(self, copy: Copy) -> None:
        existing = self.copy_for(copy.host, copy.slot)
        if existing is None:
            self.copies.append(copy)
        else:
            self.copies[self.copies.index(existing)] = copy
        self.updated_at = iso()
        if copy.status == OK:
            self.schedule_thirds()

    def to_dict(self) -> dict[str, Any]:
        return {
            "key": self.key,
            "name": self.name,
            "size": self.size,
            "sha256": self.sha256,
            "sample_hash": self.sample_hash,
            "quorum": self.quorum,
            "replica_policy": self.policy,
            "third_due": dict(self.third_due),
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "notes": self.notes,
            "copies": [c.to_dict() for c in self.copies],
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "FileRecord":
        record = cls(
            key=str(data["key"]),
            name=str(data.get("name") or "unnamed.bin"),
            size=int(data.get("size") or 0),
            sha256=data.get("sha256"),
            sample_hash=data.get("sample_hash"),
            policy=data.get("replica_policy", {}),
            third_due=dict(data.get("third_due") or {}),
            created_at=str(data.get("created_at") or iso()),
            updated_at=str(data.get("updated_at") or iso()),
            notes=str(data.get("notes") or ""),
        )
        record.copies = [Copy.from_dict(c) for c in data.get("copies", [])]
        if not record.policy:
            record.configure(DEFAULT_POLICY)
        else:
            record.schedule_thirds()
        return record
