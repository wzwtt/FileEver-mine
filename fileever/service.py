from __future__ import annotations

import threading
import time
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from typing import Iterable

from . import progress
from .browser import BrowserMinter, DirectLink
from .config import Config
from .cursor import unseal
from .errors import Challenge, NotFound, SessionExpired, Transient, UploadError
from .hosts import HttpSource, LocalSource, get_adapter
from .http import make_client, probe_range, sample_windows_from_http
from .anon import ledger_name, sample_matches, tag_sample, upload_pseudonym
from .ledger import Ledger
from .queue import can_upload
from .models import Copy, FileRecord, LOST, MISSING, OK, REPAIR_FAILED, SUPERSEDED, UNKNOWN
from .util import add_days, iso, utcnow


class FileEverService:
    def __init__(
        self,
        config: Config,
        ledger: Ledger,
        *,
        changes_dir: str | Path | None = None,
        browser: BrowserMinter | None = None,
    ):
        self.config = config
        self.ledger = ledger
        self.changes_dir = Path(changes_dir) if changes_dir else None
        self.client = make_client(config.timeout, config.proxy())
        self.browser = browser
        self._owns_browser = browser is None
        self._link_cache: dict[tuple[str, str], tuple[float, DirectLink]] = {}
        self._cursor_lock = threading.Lock()

    def close(self) -> None:
        if self.browser and self._owns_browser:
            self.browser.stop()
        self.client.close()

    def __enter__(self) -> "FileEverService":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    # ------------------------------------------------------------------
    # Link minting
    # ------------------------------------------------------------------

    def _mint(self, host: str, file_id: str) -> DirectLink:
        cache_key = (host, file_id)
        cached = self._link_cache.get(cache_key)
        if cached and time.time() - cached[0] < 240:
            return cached[1]
        if self.browser is None:
            self.browser = BrowserMinter(self.config)
            self.browser.start()
        progress.echo(f"[{host}] minting direct link ({file_id[:10]}) — clearing Cloudflare/Turnstile, this can take up to a minute...")
        link = self.browser.mint(host, file_id)
        self._link_cache[cache_key] = (time.time(), link)
        return link

    # ------------------------------------------------------------------
    # Add / upload
    # ------------------------------------------------------------------

    def add_file(
        self,
        path: str | Path,
        hosts: Iterable[str] | None = None,
        name: str | None = None,
        notes: str = "",
        verify: bool = True,
    ) -> FileRecord:
        source_path = Path(path)
        record = self.ledger.add_local(source_path, name=name, quorum=self.config.quorum, notes=notes)
        targets = list(hosts) if hosts else self._add_targets()
        for host in targets:
            existing = record.copy_for(host)
            if existing and existing.id and existing.status != MISSING:
                if verify and existing.status != OK:
                    self.check_copy(record, existing)
            else:
                self._upload_local(record, host, source_path, verify=verify)
            self.ledger.save(record, self.changes_dir)
        self.ledger.rebuild_manifest()
        return record

    def _add_targets(self) -> list[str]:
        """Hosts a local add uploads to: one seed copy by default, Actions
        replicates to the remaining hosts (ok_count < quorum triggers repair)."""
        configured = self.config.add_hosts
        enabled = self.config.enabled_hosts()
        if configured == "all":
            return enabled
        if isinstance(configured, int):
            return enabled[:configured]
        return configured

    def _upload_local(self, record: FileRecord, host: str, path: Path, verify: bool = True) -> None:
        adapter = get_adapter(host, self.config)
        copy = record.copy_for(host) or Copy(host=host, id="", url="", status=UNKNOWN)
        try:
            result = self._do_upload(record, copy, adapter, LocalSource(path), record.size)
        except Challenge as exc:
            self._set_copy(record, host, status=UNKNOWN, error=type(exc).__name__)
            return
        except Exception as exc:  # noqa: BLE001 - keep other hosts going
            self._set_copy(record, host, status=REPAIR_FAILED, error=type(exc).__name__)
            return
        self._finish_upload(record, copy, result, verify=verify)

    # ------------------------------------------------------------------
    # Upload plumbing (resume + progress persistence)
    # ------------------------------------------------------------------

    def _upload_name(self, record: FileRecord) -> str:
        """Filename for uploads: real name, host-page pseudonym, or ledger name."""
        name = record.plain_name or record.name
        if self.config.upload_anon_names:
            return upload_pseudonym(name)
        return name

    def _sample_ok(self, record: FileRecord, link: DirectLink) -> bool:
        """Re-read the sample windows from a link and compare to the ledger.

        Raises on network errors; returns False on a content mismatch.
        """
        first, last = sample_windows_from_http(self.client, link.url, record.size, link.headers)
        return sample_matches(record.sample_hash, first, last)

    def _save_part_cursor(self, record: FileRecord, copy: Copy, state: dict | None) -> None:
        """Persist per-part progress so a later run can resume the transfer."""
        with self._cursor_lock:
            # Concurrent workers may deliver an older snapshot after a newer one.
            previous = copy.part_cursor or {}
            if state and previous.get("upload_id") == state.get("upload_id") and (
                previous.get("completion_token") == state.get("completion_token")
            ):
                if len(previous.get("done", [])) > len(state.get("done", [])):
                    return
                if len(previous.get("etags", {})) > len(state.get("etags", {})):
                    return
            copy.part_cursor = state
            record.upsert_copy(copy)
            self.ledger.save(record, self.changes_dir)

    def _do_upload(
        self,
        record: FileRecord,
        copy: Copy,
        adapter,
        source,
        size: int,
    ):
        """Run one adapter upload with resume cursor, progress and persistence.

        On SessionExpired the stored cursor is cleared so the next run restarts
        the transfer from scratch instead of hitting the same dead session.
        """
        prog = progress.UploadProgress(f"[{copy.host}] {ledger_name(record.name)}")
        prog.set_totals(0, size)

        def _pcb(phase: str, done: int, total: int) -> None:
            prog.update(phase, done, total)

        try:
            result = adapter.upload(
                source,
                self._upload_name(record),
                size,
                cursor=unseal(copy.part_cursor, record.key, copy.host),
                on_progress=lambda state: self._save_part_cursor(record, copy, state),
                progress_cb=_pcb,
            )
        except SessionExpired as exc:
            self._save_part_cursor(record, copy, None)
            raise UploadError(f"upload session expired, will restart from scratch: {exc}") from exc
        finally:
            prog.close()
        copy.part_cursor = None
        return result

    def _finish_upload(self, record: FileRecord, copy: Copy, result, verify: bool = True) -> None:
        copy.id = result.id
        copy.url = result.url
        copy.read_mode = "browser"
        copy.status = UNKNOWN
        copy.missing_hits = 0
        copy.size = result.size
        copy.last_checked = None
        copy.last_ok = None
        copy.next_check = iso()
        copy.next_refresh = add_days(iso(), self.config.refresh_interval_days)
        copy.error = None
        copy.fingerprint = None
        record.upsert_copy(copy)
        self.ledger.save(record, self.changes_dir)
        if verify:
            self.check_copy(record, copy)
            self.ledger.save(record, self.changes_dir)

    def adopt(
        self,
        host: str,
        file_id: str,
        name: str | None = None,
        size: int | None = None,
        repair: bool = False,
    ) -> FileRecord:
        """Register an existing host copy without downloading it.

        This is the path for files that already live on Buzzheavier (or another
        host): mint the page once to learn name/size, write the record, then let
        the normal repair flow fill the other hosts from this source.
        """
        existing = self.ledger.find_by_host_id(host, file_id)
        if existing:
            self.check_copy(existing, existing.copy_for(host))
            if repair:
                self.repair_file(existing)
            self.ledger.save(existing, self.changes_dir)
            return existing
        link = self._mint(host, file_id)
        final_size = int(size or link.size or 0)
        final_name = name or link.name or file_id
        record = FileRecord(
            key=self.ledger.new_key(),
            name=final_name,
            size=final_size,
            quorum=self.config.quorum,
        )
        record.plain_name = final_name
        copy = Copy(
            host=host,
            id=file_id,
            url=self._public_url(host, file_id),
            read_mode="browser",
            status=UNKNOWN,
            size=final_size or None,
            next_check=iso(),
        )
        record.upsert_copy(copy)
        self.ledger.save(record, self.changes_dir)
        self.check_copy(record, copy)
        self.ledger.save(record, self.changes_dir)
        if repair:
            self.repair_file(record)
            self.ledger.save(record, self.changes_dir)
        return record

    @staticmethod
    def _public_url(host: str, file_id: str) -> str:
        if host == "buzzheavier":
            return f"https://buzzheavier.com/{file_id}"
        if host == "zerofs":
            return f"https://zerofs.link/f/{file_id}/"
        if host == "vikingfile":
            return f"https://vikingfile.com/f/{file_id}"
        return ""

    def _set_copy(self, record: FileRecord, host: str, *, status: str, error: str | None = None) -> None:
        copy = record.copy_for(host) or Copy(host=host, id="", url="", status=status)
        copy.status = status
        copy.error = error
        copy.last_checked = iso()
        if status != OK:
            copy.next_check = add_days(iso(), 1)
        record.upsert_copy(copy)

    # ------------------------------------------------------------------
    # Check / keepalive
    # ------------------------------------------------------------------

    def check_copy(self, record: FileRecord, copy: Copy) -> Copy:
        if not copy.id:
            return copy
        copy.last_checked = iso()
        copy.next_check = add_days(iso(), 1)
        try:
            link = self._mint(copy.host, copy.id)
            size = probe_range(self.client, link.url, link.headers)
            if not size or (record.size and size != record.size):
                raise Transient("size mismatch or unavailable")
            record.size = copy.size = size
            if not record.sample_hash:
                windows = sample_windows_from_http(self.client, link.url, size, link.headers)
                record.sample_hash = tag_sample(*windows)
            elif not self._sample_ok(record, link):
                copy.status = REPAIR_FAILED
                copy.error = "sample mismatch"
                record.upsert_copy(copy)
                return copy
            copy.status = OK
            copy.missing_hits = 0
            copy.last_ok = iso()
            copy.next_check = add_days(iso(), self.config.check_interval_days)
            if not copy.next_refresh:
                copy.next_refresh = add_days(iso(), self.config.refresh_interval_days)
            copy.error = None
            copy.fingerprint = link.fingerprint
        except NotFound:
            self._link_cache.pop((copy.host, copy.id), None)
            copy.missing_hits += 1
            copy.status = MISSING if copy.missing_hits >= 2 else UNKNOWN
            copy.error = "HTTP 404/410 confirmed" if copy.status == MISSING else "HTTP 404/410 awaiting confirmation"
            if copy.status == MISSING:
                copy.next_check = iso()
        except Exception as exc:
            self._link_cache.pop((copy.host, copy.id), None)
            copy.missing_hits = 0
            copy.status = UNKNOWN
            copy.error = f"verification unavailable ({type(exc).__name__})"
            if copy.host == "vikingfile" and isinstance(exc, Challenge):
                try:
                    info = get_adapter(copy.host, self.config).exists(copy.id)
                    if info and info.get("hash") == copy.id and int(info.get("size", -1)) == record.size:
                        copy.error = "VikingFile confirms presence and size; download blocked"
                except Exception:
                    pass  # Metadata cannot establish readability or deletion.
        record.upsert_copy(copy)
        progress.echo(f"[{copy.host}] check: {copy.status}")
        return copy

    def keepalive_copy(self, record: FileRecord, copy: Copy) -> Copy:
        return self.check_copy(record, copy)

    # ------------------------------------------------------------------
    # Repair / refresh
    # ------------------------------------------------------------------

    def repair_file(self, record: FileRecord, hosts: Iterable[str] | None = None) -> FileRecord:
        targets = list(hosts) if hosts else self.config.enabled_hosts()
        if record.size <= 0:
            if "size unknown; cannot repair" not in record.notes:
                record.notes = (record.notes + " size unknown; cannot repair").strip()
            self.ledger.save(record, self.changes_dir)
            return record
        if record.copies and all(c.status in (MISSING, LOST) and not c.pending_id for c in record.copies):
            for c in record.copies:
                c.status = LOST
            self.ledger.save(record, self.changes_dir)
            return record
        targets = [h for h in targets if can_upload(record.copy_for(h))]
        if not targets or not record.needs_repair:
            return record
        for candidate in sorted(record.ok_copies, key=lambda c: c.last_ok or "", reverse=True):
            self.check_copy(record, candidate)
            self.ledger.save(record, self.changes_dir)
            if candidate.status == OK:
                source_link = self._mint(candidate.host, candidate.id)
                break
        else:
            return record
        source = HttpSource(self.client, source_link.url, record.size, source_link.headers)
        for host in targets:
            if not record.needs_repair:
                break
            copy = record.copy_for(host) or Copy(host=host, id="")
            copy.id = copy.url = ""
            copy.missing_hits = 0
            copy.status = REPAIR_FAILED
            record.upsert_copy(copy)
            try:
                result = self._do_upload(record, copy, get_adapter(host, self.config), source, record.size)
            except Exception as exc:
                self._set_copy(record, host, status=REPAIR_FAILED, error=f"upload failed ({type(exc).__name__})")
                self.ledger.save(record, self.changes_dir)
                continue
            self._finish_upload(record, copy, result)
        return record

    def refresh_copy(self, record: FileRecord, copy: Copy) -> Copy:
        """Keep the old ID until its replacement passes size and sample checks."""
        copy.next_refresh = add_days(iso(), 1)
        if not copy.pending_id:
            if copy.status != OK or self.check_copy(record, copy).status != OK:
                return copy
            link = self._mint(copy.host, copy.id)
            source = HttpSource(self.client, link.url, record.size, link.headers)
            try:
                result = self._do_upload(record, copy, get_adapter(copy.host, self.config), source, record.size)
            except Exception as exc:
                copy.error = f"refresh upload failed ({type(exc).__name__})"
                return copy
            copy.pending_id = result.id
            self.ledger.save(record, self.changes_dir)
        pending = Copy(host=copy.host, id=copy.pending_id,
                       url=self._public_url(copy.host, copy.pending_id),
                       missing_hits=copy.pending_hits)
        self.check_copy(replace(record, copies=[]), pending)
        copy.pending_hits = pending.missing_hits
        if pending.status == OK:
            record.upsert_copy(pending)
            return pending
        if pending.status in (MISSING, REPAIR_FAILED):
            copy.pending_id = None
            copy.pending_hits = 0
        copy.error = f"refresh pending: {pending.error}"
        if _due(copy.next_check):
            self.check_copy(record, copy)
        return copy

    # ------------------------------------------------------------------
    # Batch sync
    # ------------------------------------------------------------------

    def sync(self, keys: Iterable[str], host: str | None = None, *, verify_only: bool = False) -> list[FileRecord]:
        changed: list[FileRecord] = []
        for key in keys:
            record = self.ledger.load(key)
            if not record:
                raise ValueError("planned record missing from ledger")
            before = record.to_dict()
            had_source = bool(record.ok_count)
            standby = {c.host for c in record.copies if c.status == UNKNOWN and not c.missing_hits}
            targets = [h for h in self.config.enabled_hosts() if not host or host == h]
            for copy in list(record.copies):
                if copy.host not in targets or not copy.id or copy.status in (SUPERSEDED, LOST):
                    continue
                if verify_only:
                    if copy.status != MISSING:
                        self.keepalive_copy(record, copy)
                    continue
                if (copy.status == OK or copy.pending_id) and copy.next_refresh and _due(copy.next_refresh):
                    standby.discard(copy.host)
                    self.refresh_copy(record, copy)
                elif copy.status != MISSING and _due(copy.next_check):
                    standby.discard(copy.host)
                    self.keepalive_copy(record, copy)
            if targets and record.needs_repair and not verify_only:
                self.repair_file(record, targets)
                # One emergency recheck when the last source disappears. Never
                # count a second 404 in the same pass or retry a failed mint twice.
                if had_source and not record.ok_count:
                    for copy in record.copies:
                        if copy.host in targets and copy.host in standby and copy.id:
                            self.check_copy(record, copy)
                            if copy.status == OK:
                                self.repair_file(record, targets)
                                break
            if not record.ok_count:
                critical_retry = iso(utcnow() + timedelta(hours=6))
                for copy in record.copies:
                    if (copy.host in targets and copy.id and copy.status == UNKNOWN and not copy.missing_hits
                            and copy.next_check and copy.next_check > critical_retry):
                        copy.next_check = critical_retry
            if record.to_dict() == before:
                continue
            self.ledger.save(record, self.changes_dir)
            changed.append(record)
        self.ledger.rebuild_manifest()
        return changed


def _due(value: str | None) -> bool:
    if not value:
        return True
    from .util import is_due
    return is_due(value)

