from __future__ import annotations

import threading
import time
from pathlib import Path
from typing import Iterable

import httpx

from . import progress
from .browser import BrowserMinter, DirectLink
from .config import Config
from .errors import Challenge, FileEverError, NotFound, RangeNotSupported, SessionExpired, Transient, UploadError
from .hosts import HttpSource, LocalSource, get_adapter
from .http import head_size, make_client, probe_range, sample_from_http, sample_windows_from_http
from .anon import is_redacted, ledger_name, sample_matches, tag_sample, upload_pseudonym
from .ledger import Ledger
from .models import Copy, FileRecord, LOST, MISSING, OK, REPAIR_FAILED, SUPERSEDED, UNKNOWN
from .util import add_days, iso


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
            self._set_copy(record, host, status=UNKNOWN, error=str(exc))
            return
        except Exception as exc:  # noqa: BLE001 - keep other hosts going
            self._set_copy(record, host, status=REPAIR_FAILED, error=str(exc))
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
                cursor=copy.part_cursor,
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
        copy.status = OK if verify else UNKNOWN
        copy.size = result.size
        copy.last_checked = iso()
        copy.last_ok = iso() if verify else None
        copy.next_check = add_days(iso(), self.config.check_interval_days) if verify else iso()
        copy.next_refresh = add_days(iso(), self.config.refresh_interval_days)
        copy.error = None
        copy.fingerprint = None
        record.upsert_copy(copy)
        # Verify readability immediately; a successful upload does not prove the
        # browser can mint a working direct link for this host.
        if verify:
            try:
                self.check_copy(record, copy)
            except Exception:
                pass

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
        if final_size > 0:
            try:
                first, last = sample_windows_from_http(self.client, link.url, final_size, link.headers)
                record.sample_hash = tag_sample(first, last)
            except Exception:
                pass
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
        if not record.size and copy.size:
            record.size = copy.size
        if record.size and not record.sample_hash:
            try:
                first, last = sample_windows_from_http(self.client, link.url, record.size, link.headers)
                record.sample_hash = tag_sample(first, last)
            except Exception:
                pass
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
        adapter = get_adapter(copy.host, self.config)
        try:
            if copy.host == "vikingfile" and hasattr(adapter, "exists"):
                info = adapter.exists(copy.id)
                if not info:
                    raise NotFound("VikingFile check-file says missing")
            link = self._mint(copy.host, copy.id)
            size = self._verify_link(record, link)
            copy.status = OK
            copy.size = size
            if not record.size:
                record.size = size
            copy.last_checked = iso()
            copy.last_ok = iso()
            copy.next_check = add_days(iso(), self.config.check_interval_days)
            if not copy.next_refresh:
                copy.next_refresh = add_days(iso(), self.config.refresh_interval_days)
            copy.error = None
            copy.fingerprint = link.fingerprint
        except NotFound as exc:
            copy.status = MISSING
            copy.last_checked = iso()
            copy.error = str(exc)
            copy.next_check = add_days(iso(), 1)
        except Challenge as exc:
            copy.status = UNKNOWN
            copy.last_checked = iso()
            copy.error = str(exc)
            copy.next_check = add_days(iso(), 1)
        except (Transient, httpx.HTTPError) as exc:
            copy.status = UNKNOWN
            copy.last_checked = iso()
            copy.error = str(exc)
            copy.next_check = add_days(iso(), 1)
        except FileEverError as exc:
            copy.status = UNKNOWN
            copy.last_checked = iso()
            copy.error = str(exc)
            copy.next_check = add_days(iso(), 1)
        record.upsert_copy(copy)
        detail = f" ({copy.error})" if copy.error else ""
        progress.echo(f"[{copy.host}] check {copy.id[:10]}: {copy.status}{detail}")
        return copy

    def _verify_link(self, record: FileRecord, link: DirectLink) -> int:
        size = link.size
        try:
            probed = probe_range(self.client, link.url, link.headers)
            if probed is not None:
                size = probed
        except (Challenge, NotFound):
            raise
        except Exception:
            # Fall back to HEAD only when GET+Range itself did not answer.
            try:
                head = head_size(self.client, link.url, link.headers)
                if head is not None:
                    size = head
            except (Challenge, NotFound):
                raise
            except Exception:
                pass
        if size is None:
            size = record.size
        if record.size and size and size != record.size:
            raise Transient(f"size mismatch: host={size}, ledger={record.size}")
        return int(size or record.size)

    def keepalive_copy(self, record: FileRecord, copy: Copy) -> Copy:
        return self.check_copy(record, copy)

    # ------------------------------------------------------------------
    # Repair / refresh
    # ------------------------------------------------------------------

    def repair_file(self, record: FileRecord, hosts: Iterable[str] | None = None) -> FileRecord:
        targets = list(hosts) if hosts else self.config.enabled_hosts()
        if record.size <= 0:
            record.notes = (record.notes + " size unknown; cannot repair").strip()
            self.ledger.save(record, self.changes_dir)
            return record
        source_link: DirectLink | None = None
        for candidate in sorted(record.ok_copies, key=lambda c: c.last_ok or "", reverse=True):
            try:
                link = self._mint(candidate.host, candidate.id)
                if record.sample_hash and not self._sample_ok(record, link):
                    continue
                source_link = link
                break
            except Exception:
                continue
        if source_link is None:
            # No readable source. If every copy is missing, record the fact; do not
            # invent a copy. The caller can alert or add the file again.
            if record.copies and all(c.status in (MISSING, LOST) for c in record.copies):
                for c in record.copies:
                    c.status = LOST
                self.ledger.save(record, self.changes_dir)
            return record

        source = HttpSource(self.client, source_link.url, record.size, source_link.headers)
        for host in targets:
            existing = record.copy_for(host)
            if existing and existing.status == OK:
                continue
            adapter = get_adapter(host, self.config)
            copy = existing or Copy(host=host, id="", url="", status=UNKNOWN)
            try:
                result = self._do_upload(record, copy, adapter, source, record.size)
            except Challenge as exc:
                self._set_copy(record, host, status=UNKNOWN, error=str(exc))
                continue
            except Exception as exc:  # noqa: BLE001
                self._set_copy(record, host, status=REPAIR_FAILED, error=str(exc))
                continue
            self._finish_upload(record, copy, result, verify=False)
            if record.sample_hash:
                try:
                    target_link = self._mint(host, result.id)
                    if not self._sample_ok(record, target_link):
                        copy.status = REPAIR_FAILED
                        copy.error = "sample mismatch after upload"
                except Exception as exc:  # noqa: BLE001
                    copy.status = REPAIR_FAILED
                    copy.error = f"sample check failed: {exc}"
            if copy.status != REPAIR_FAILED:
                copy.status = OK
                copy.last_ok = iso()
            record.upsert_copy(copy)
            if copy.status == OK:
                try:
                    self.check_copy(record, copy)
                except Exception:
                    pass
            self.ledger.save(record, self.changes_dir)
        return record

    def refresh_copy(self, record: FileRecord, copy: Copy) -> Copy:
        """Re-upload to the same host before a free-tier retention deadline."""
        try:
            source_link = self._mint(copy.host, copy.id)
        except Exception as exc:  # noqa: BLE001
            copy.error = f"refresh source unavailable: {exc}"
            return copy
        if record.sample_hash:
            try:
                if not self._sample_ok(record, source_link):
                    copy.error = "refresh source sample mismatch"
                    copy.next_refresh = add_days(iso(), 1)
                    return copy
            except Exception as exc:  # noqa: BLE001
                copy.error = f"refresh sample check failed: {exc}"
                copy.next_refresh = add_days(iso(), 1)
                return copy
        adapter = get_adapter(copy.host, self.config)
        source = HttpSource(self.client, source_link.url, record.size, source_link.headers)
        try:
            result = self._do_upload(record, copy, adapter, source, record.size)
        except Exception as exc:  # noqa: BLE001
            copy.error = f"refresh upload failed: {exc}"
            copy.next_refresh = add_days(iso(), 1)
            return copy
        copy.id = result.id
        copy.url = result.url
        copy.status = OK
        copy.last_checked = iso()
        copy.last_ok = iso()
        copy.next_check = add_days(iso(), self.config.check_interval_days)
        copy.next_refresh = add_days(iso(), self.config.refresh_interval_days)
        copy.error = None
        self.check_copy(record, copy)
        return copy

    # ------------------------------------------------------------------
    # Batch sync
    # ------------------------------------------------------------------

    def sync(self, keys: Iterable[str], host: str | None = None) -> list[FileRecord]:
        changed: list[FileRecord] = []
        for key in keys:
            record = self.ledger.load(key)
            if not record:
                continue
            before = record.to_dict()
            if record.needs_repair:
                self.repair_file(record)
            for copy in list(record.copies):
                if host and copy.host != host:
                    continue
                if copy.status in (SUPERSEDED, LOST):
                    continue
                if copy.status == MISSING:
                    continue
                if copy.next_refresh and _due(copy.next_refresh):
                    self.refresh_copy(record, copy)
                elif not copy.next_check or _due(copy.next_check):
                    self.check_copy(record, copy)
                elif copy.status == UNKNOWN:
                    self.check_copy(record, copy)
            self.ledger.save(record, self.changes_dir)
            if record.to_dict() != before:
                changed.append(record)
        self.ledger.rebuild_manifest()
        return changed


def _due(value: str | None) -> bool:
    if not value:
        return True
    from .util import is_due
    return is_due(value)

