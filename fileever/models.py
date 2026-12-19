from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from .anon import ledger_name, redaction_key
from .util import iso
from .cursor import seal

# Copy status values.
OK = "ok"
UNKNOWN = "unknown"
MISSING = "missing"
REPAIR_FAILED = "repair_failed"
SUPERSEDED = "superseded"
LOST = "lost"

STATUSES = {OK, UNKNOWN, MISSING, REPAIR_FAILED, SUPERSEDED, LOST}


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

    def to_dict(self, record_key: str = "") -> dict[str, Any]:
        return {
            "host": self.host,
            "id": self.id,
            "url": "" if redaction_key() is not None else self.url,
            "read_mode": self.read_mode,
            "status": self.status,
            "size": self.size,
            "last_checked": self.last_checked,
            "last_ok": self.last_ok,
            "next_check": self.next_check,
            "next_refresh": self.next_refresh,
            "part_cursor": seal(self.part_cursor, record_key, self.host),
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
            host=str(data.get("host", "")),
            id=str(data.get("id", "")),
            url=str(data.get("url", "")),
            read_mode=str(data.get("read_mode", "browser")),
            # Legacy missing was based on one response. Recheck before replacing.
            status=UNKNOWN if legacy_missing else str(data.get("status", UNKNOWN)),
            missing_hits=int(data.get("missing_hits", int(data.get("status") == MISSING))),
            pending_id=data.get("pending_id"),
            pending_hits=int(data.get("pending_hits", 0)),
            size=data.get("size"),
            last_checked=data.get("last_checked"),
            last_ok=data.get("last_ok"),
            next_check=None if legacy_missing else data.get("next_check"),
            next_refresh=data.get("next_refresh"),
            part_cursor=data.get("part_cursor"),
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
    quorum: int = 3
    copies: list[Copy] = field(default_factory=list)
    created_at: str = field(default_factory=lambda: iso())
    updated_at: str = field(default_factory=lambda: iso())
    notes: str = ""
    # Plaintext file name for the current run only; never serialized. Keeps the
    # real name available for uploads while the ledger persists a pseudonym
    # (see fileever/anon.py).
    plain_name: str | None = field(default=None, repr=False, compare=False)

    @property
    def ok_copies(self) -> list[Copy]:
        return [c for c in self.copies if c.status == OK]

    @property
    def ok_count(self) -> int:
        return len(self.ok_copies)

    @property
    def needs_repair(self) -> bool:
        return self.ok_count < self.quorum

    def copy_for(self, host: str) -> Copy | None:
        for copy in self.copies:
            if copy.host == host:
                return copy
        return None

    def upsert_copy(self, copy: Copy) -> None:
        existing = self.copy_for(copy.host)
        if existing is None:
            self.copies.append(copy)
        else:
            self.copies[self.copies.index(existing)] = copy
        self.updated_at = iso()

    def to_dict(self) -> dict[str, Any]:
        # With a redaction key set, the full content hash and the host page URL
        # are withheld from disk: both would defeat the pseudonym (the URL page
        # shows the real filename; the hash fingerprints the content).
        private = redaction_key() is not None
        return {
            "key": self.key,
            "name": ledger_name(self.name),
            "size": self.size,
            "sha256": None if private else self.sha256,
            "sample_hash": self.sample_hash,
            "quorum": self.quorum,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "notes": self.notes,
            "copies": [c.to_dict(self.key) for c in self.copies],
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "FileRecord":
        record = cls(
            key=str(data["key"]),
            name=str(data.get("name") or "unnamed.bin"),
            size=int(data.get("size") or 0),
            sha256=data.get("sha256"),
            sample_hash=data.get("sample_hash"),
            quorum=int(data.get("quorum") or 3),
            created_at=str(data.get("created_at") or iso()),
            updated_at=str(data.get("updated_at") or iso()),
            notes=str(data.get("notes") or ""),
        )
        record.copies = [Copy.from_dict(c) for c in data.get("copies", [])]
        return record
