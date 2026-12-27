from __future__ import annotations

import os
import shutil
from hashlib import sha256
from pathlib import Path
from typing import Iterable

from .models import FileRecord, OK
from .util import atomic_write_json, iso, read_json, safe_name, sha256_file, local_sample, sample_hash


class Ledger:
    """Per-file JSON records under data/files/<prefix>/<key>.json.

    A single giant JSON file becomes painful at thousands of files: every status
    change rewrites the whole file. Per-file records keep diffs small and let the
    GitHub Actions commit step merge only the records that changed.
    """

    def __init__(self, root: str | Path, policy=None):
        self.policy = policy or {}
        self._batch_bases: dict[Path, str | None] = {}
        self.root = Path(root)
        self.files_dir = self.root / "files"
        self.manifest_path = self.root / "manifest.json"

    def ensure(self) -> None:
        self.files_dir.mkdir(parents=True, exist_ok=True)

    def path_for(self, key: str) -> Path:
        prefix = key[:2] if len(key) >= 2 else "00"
        return self.files_dir / prefix / f"{key}.json"

    def cursor_path(self, record, copy):
        # Never store upload authorizations inside the Git ledger or CI artifacts.
        base = Path(os.getenv("LOCALAPPDATA") or Path.home() / ".cache")
        identity = (str(self.root.resolve()), record.key, record.size, record.sample_hash, copy.label, copy.id)
        filename = sha256(repr(identity).encode()).hexdigest() + ".json"
        return base / "FileEver" / "resume" / filename

    def save_cursor(self, record, copy, state):
        path = self.cursor_path(record, copy)
        if state is None:
            path.unlink(missing_ok=True)
        else:
            path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            atomic_write_json(path, state)

    def _decode(self, data):
        record = FileRecord.from_dict(data)
        record.configure(self.policy)
        for copy in record.copies:
            copy.part_cursor = read_json(self.cursor_path(record, copy))
        return record

    def load(self, key: str) -> FileRecord | None:
        data = read_json(self.path_for(key))
        return self._decode(data) if data else None

    def all(self) -> list[FileRecord]:
        records: list[FileRecord] = []
        if not self.files_dir.exists():
            return records
        for path in sorted(self.files_dir.rglob("*.json")):
            data = read_json(path)
            if not data or data.get("key") != path.stem:
                raise ValueError("invalid ledger record or mismatched file key")
            records.append(self._decode(data))
        return records

    def save(self, record: FileRecord, changes_dir: str | Path | None = None) -> Path:
        record.configure(self.policy)
        record.updated_at = iso()
        path = self.path_for(record.key)
        payload = record.to_dict()
        if changes_dir:
            # Multiple checkpoints in a job share the original data-branch version.
            artifact = Path(changes_dir) / f"{record.key}.json"
            if artifact not in self._batch_bases:
                self._batch_bases[artifact] = sha256_file(path) if path.exists() else None
        atomic_write_json(path, payload)
        if changes_dir:
            atomic_write_json(artifact, {**payload, "_base_sha256": self._batch_bases[artifact]})
        return path

    def delete(self, key: str) -> None:
        path = self.path_for(key)
        if path.exists():
            path.unlink()

    def find_by_host_id(self, host: str, file_id: str) -> FileRecord | None:
        for record in self.all():
            for copy in record.copies:
                if copy.host == host and copy.id == file_id:
                    return record
        return None

    def new_key(self, content_hash: str | None = None) -> str:
        if content_hash:
            return "f_" + content_hash[:16]
        import secrets
        return "f_" + secrets.token_hex(8)

    def add_local(
        self,
        path: str | Path,
        name: str | None = None,
        notes: str = "",
    ) -> FileRecord:
        source = Path(path)
        size = source.stat().st_size
        digest = sha256_file(source)
        key = self.new_key(digest)
        first, last = local_sample(source, size)
        record = FileRecord(
            key=key,
            name=safe_name(name or source.name),
            size=size,
            sha256=digest,
            sample_hash=sample_hash(first, last),
            notes=notes,
        )
        # Same content re-added: keep the existing copies (including any
        # part_cursor) so an interrupted upload can resume instead of being
        # wiped by the fresh record.
        existing = self.load(key)
        if existing is not None and existing.key == key:
            record.copies = existing.copies
            record.policy = existing.policy
            record.third_due = dict(existing.third_due)
            if not notes:
                record.notes = existing.notes
        self.save(record)
        return record

    def rebuild_manifest(self) -> dict:
        entries = []
        for record in self.all():
            entries.append({
                "key": record.key,
                "name": record.name,
                "size": record.size,
                "quorum": record.quorum,
                "third_due": record.third_due,
                "ok_count": record.ok_count,
                "complete": not record.needs_repair,
                "replica_policy": record.policy,
                "updated_at": record.updated_at,
                "copies": [
                    {"host": c.host, "slot": c.slot, "status": c.status, "next_check": c.next_check}
                    for c in record.copies
                ],
            })
        payload = {
            "version": 1,
            "updated_at": iso(),
            "file_count": len(entries),
            "files": entries,
        }
        atomic_write_json(self.manifest_path, payload)
        return payload

    def summary(self) -> dict:
        records = self.all()
        ok = sum(1 for r in records if not r.needs_repair)
        needs = sum(1 for r in records if r.needs_repair)
        return {
            "files": len(records),
            "healthy": ok,
            "needs_repair": needs,
            "copies": sum(len(r.copies) for r in records),
            "ok_copies": sum(r.ok_count for r in records),
        }

    def merge_changes(self, changes_dir: str | Path) -> int:
        """Copy per-file records from a changes directory into the ledger."""
        pending = []
        source = Path(changes_dir)
        if not source.exists():
            return 0
        for path in source.glob("*.json"):
            data = read_json(path)
            if not data or data.get("key") != path.stem:
                raise ValueError("invalid batch record or mismatched file key")
            target = self.path_for(path.stem)
            current = sha256_file(target) if target.exists() else None
            if "_base_sha256" not in data or data["_base_sha256"] != current:
                raise ValueError(f"Stale batch for {path.stem}. Rerun sync against the latest ledger.")
            pending.append(FileRecord.from_dict(data))
        for record in pending:
            self.save(record)
        return len(pending)

    def clear(self) -> None:
        if self.files_dir.exists():
            shutil.rmtree(self.files_dir)
        if self.manifest_path.exists():
            self.manifest_path.unlink()
