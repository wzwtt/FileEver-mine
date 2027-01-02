from __future__ import annotations

import os
import re
import sys
import threading
import time
from dataclasses import replace
from datetime import timedelta
from html.parser import HTMLParser
from pathlib import Path
from typing import Callable, Iterable

import httpx

from . import progress
from .browser import BrowserMinter, DirectLink
from .config import Config
from .errors import Challenge, NotFound, PartSessionGone, SessionExpired, SourceReadError, Transient, UploadError
from .hosts import HttpSource, LocalSource, get_adapter
from .http import make_client, probe_range, sample_windows_from_http
from .ledger import Ledger
from .resume import checkpoint
from .queue import can_upload, checkable, terminal_loss
from .models import Copy, FileRecord, LOST, MISSING, OK, PRESENT, REPAIR_FAILED, SUPERSEDED, UNKNOWN
from .util import sample_hash, add_days, iso, utcnow


class _ListingParser(HTMLParser):
    """Match an actual control, including unquoted IDs in minified HTML."""

    def __init__(self, marker: str):
        super().__init__()
        self.marker = marker
        self.found = False

    def handle_starttag(self, tag, attrs):
        if tag in ("button", "a", "input") and ("id", self.marker) in attrs:
            self.found = True


class FileEverService:
    def __init__(
        self,
        config: Config,
        ledger: Ledger,
        *,
        changes_dir: str | Path | None = None,
        browser: BrowserMinter | None = None,
        on_progress: Callable[[str, int, int], None] | None = None,
    ):
        self.config = config
        self.ledger = ledger
        ledger.policy = config.policy
        self.changes_dir = Path(changes_dir) if changes_dir else None
        self.client = make_client(config.timeout, config.proxy())
        self.browser = browser
        self.on_progress = on_progress
        self.on_replica = None
        self._owns_browser = browser is None
        self._link_cache: dict[tuple[str, str], tuple[float, DirectLink]] = {}
        self._cursor_lock = threading.Lock()
        budget = int(os.getenv("FILEEVER_BATCH_SECONDS") or 0)
        self.deadline = time.monotonic() + budget if budget else None
        self._parts = (0, 0)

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
        policy = self.config.policy
        if hosts is None and self.config.raw.get("add_hosts", 1) != 1:
            raise ValueError("Remove add_hosts. Local add accepts one readable --host.")
        targets = list(hosts) if hosts is not None else [
            next(h for h, mode in policy.items() if mode == "read_write")
        ]
        if len(targets) != 1 or policy.get(targets[0]) != "read_write":
            raise ValueError("Choose exactly one enabled read_write seed host")
        host = targets[0]
        source_path = Path(path)
        record = self.ledger.add_local(source_path, name=name, notes=notes)
        # Reuse a surviving sibling even when slot 1 disappeared. Only sync
        # expands a seed into the complete set of replica slots.
        seeds = [c for c in record.copies if record.readable(c) and c.id
                 and c.status not in (MISSING, LOST, SUPERSEDED)]
        if verify and not record.ok_count:
            for seed in seeds:
                if self.on_progress:
                    self.on_progress("verify", 0, 0)
                self.check_copy(record, seed)
                if seed.status == OK:
                    break
        if all(c.status == MISSING for c in seeds):
            reseeding = record.needs_manual_recovery
            self._upload_local(record, host, source_path, verify=verify)
            if reseeding and record.copy_for(host).status in (OK, UNKNOWN) and record.copy_for(host).id:
                # A new local seed after total loss starts a new generation.
                # Keep the old IDs in Git history, not as immediate third targets.
                record.third_due.clear()
                record.copies = [c for c in record.copies if not (
                    record.readable(c) and c.slot == 3 and c.status in (MISSING, LOST))]
        self.ledger.save(record, self.changes_dir)
        self.ledger.rebuild_manifest()
        return record

    def _upload_local(self, record: FileRecord, host: str, path: Path, verify: bool = True, slot: int = 1) -> None:
        adapter = get_adapter(host, self.config)
        copy = record.copy_for(host, slot) or Copy(host=host, slot=slot, id="")
        try:
            result = self._do_upload(record, copy, adapter, LocalSource(path), record.size)
        except Challenge as exc:
            self._set_copy(record, host, slot=slot, status=UNKNOWN, error=type(exc).__name__)
            return
        except Exception as exc:
            self._set_copy(record, host, slot=slot, status=REPAIR_FAILED, error=type(exc).__name__)
            return
        self._finish_upload(record, copy, result, verify=verify)

    # ------------------------------------------------------------------
    # Upload plumbing (resume + progress persistence)
    # ------------------------------------------------------------------

    def _sample_ok(self, record: FileRecord, link: DirectLink) -> bool:
        """Re-read the sample windows from a link and compare to the ledger.

        Raises on network errors; returns False on a content mismatch.
        """
        first, last = sample_windows_from_http(self.client, link.url, record.size, link.headers)
        return record.sample_hash == sample_hash(first, last)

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
            self.ledger.save_cursor(record, copy, state)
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
        prog = progress.UploadProgress(f"[{copy.host}] {record.name}")
        prog.set_totals(0, size)
        self._parts = (0, 0)
        last_report = 0.0

        def _pcb(phase: str, done: int, total: int) -> None:
            nonlocal last_report
            with self._cursor_lock:
                self._parts = (max(done, self._parts[0]), total)
                now = time.monotonic()
                if self.deadline and (now - last_report >= 120 or done == total or phase == "start"):
                    print(f"[{copy.label}] transfer {done}/{total} parts", file=sys.stderr, flush=True)
                    last_report = now
                if self.deadline and now >= self.deadline and done < total:
                    raise TimeoutError("batch time budget reached")
            prog.update(phase, done, total)
            if self.on_progress:
                self.on_progress("upload", done, total)

        try:
            result = adapter.upload(
                source,
                record.name,
                size,
                cursor=copy.part_cursor,
                on_progress=lambda state: self._save_part_cursor(record, copy, state),
                progress_cb=_pcb,
            )
        except SessionExpired:
            self._save_part_cursor(record, copy, None)
            raise
        finally:
            prog.close()
        self.ledger.save_cursor(record, copy, None)
        copy.part_cursor = None
        return result

    def _finish_upload(self, record: FileRecord, copy: Copy, result, verify: bool = True) -> None:
        if not result.id or any(c.host == copy.host and c.slot != copy.slot and c.id == result.id
                                for c in record.copies):
            self._set_copy(record, copy.host, slot=copy.slot, status=REPAIR_FAILED, error="duplicate or empty upload ID")
            self.ledger.save(record, self.changes_dir)
            return
        copy.pending_id = None
        copy.pending_hits = 0
        copy.id = result.id
        copy.url = result.url
        copy.read_mode = "browser"
        copy.status = UNKNOWN
        copy.missing_hits = 0
        copy.size = result.size
        copy.last_checked = None
        copy.last_ok = None
        copy.next_check = iso()
        copy.next_refresh = None
        copy.error = None
        copy.fingerprint = None
        record.upsert_copy(copy)
        self.ledger.save(record, self.changes_dir)
        if self.on_replica:
            self.on_replica(record)
        if verify:
            if self.on_progress:
                self.on_progress("verify", 0, 0)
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
            self.check_copy(existing, next(c for c in existing.copies if c.host == host and c.id == file_id))
            if repair:
                self.repair_file(existing)
            self.ledger.save(existing, self.changes_dir)
            return existing
        link = None if self.config.policy.get(host) == "write_only" else self._mint(host, file_id)
        final_size = int(size or (link and link.size) or 0)
        final_name = name or (link and link.name) or file_id
        record = FileRecord(
            key=self.ledger.new_key(),
            name=final_name,
            size=final_size,
        )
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

    def _set_copy(self, record: FileRecord, host: str, *, slot: int = 1, status: str, error: str | None = None) -> None:
        copy = record.copy_for(host, slot) or Copy(host=host, slot=slot, id="", status=status)
        copy.status = status
        copy.error = error
        copy.last_checked = iso()
        if status != OK:
            copy.next_check = add_days(iso(), 1)
        record.upsert_copy(copy)

    # ------------------------------------------------------------------
    # Check / keepalive
    # ------------------------------------------------------------------

    def _presence(self, record: FileRecord, copy: Copy) -> None:
        if copy.host == "vikingfile":
            try:
                info = get_adapter(copy.host, self.config).exists(copy.id)
            except Exception:
                info = None
            if info and info.get("exist") and info.get("hash") == copy.id:
                size = int(info["size"])
                if size <= 0 or (record.size and size != record.size):
                    raise Transient("metadata size mismatch")
                copy.size = record.size = size
                return
        # A negative API result alone is inconclusive. Require a file page
        # 404/410 for deletion, and a recognizable download control for presence.
        url = self._public_url(copy.host, copy.id)
        markers = {"zerofs": "download-btn", "vikingfile": "download-link", "buzzheavier": "hx-get"}
        with self.client.stream("GET", url, follow_redirects=False) as response:
            if response.status_code in (404, 410):
                raise NotFound(status_code=response.status_code)
            if response.status_code != 200 or "text/html" not in response.headers.get("content-type", "").lower():
                raise Transient("file page unavailable")
            body = bytearray()
            for chunk in response.iter_bytes(16384):
                body.extend(chunk)
                if len(body) >= 1024 * 1024:
                    break
            html = body.decode("utf-8", "replace")
            if copy.host == "buzzheavier":
                found = f"/{copy.id}/download" in html and "hx-get" in html
            else:
                parser = _ListingParser(markers[copy.host])
                parser.feed(html)
                found = parser.found
            if not found:
                raise Transient("unrecognized file page")

    def check_copy(self, record: FileRecord, copy: Copy) -> Copy:
        record.configure(self.config.policy)
        if not copy.id:
            return copy
        copy.last_checked = iso()
        copy.next_check = add_days(iso(), 1)
        try:
            if not record.readable(copy):
                copy.next_refresh = None
                self._presence(record, copy)
                copy.status = PRESENT
                copy.error = None
                copy.missing_hits = 0
                copy.next_check = add_days(iso(), self.config.check_interval_days)
                record.upsert_copy(copy)
                return copy
            if (record.sample_hash or "").startswith("v2:"):
                copy.status = UNKNOWN
                copy.error = "Legacy keyed sample cannot be verified. Re-add the original file."
                record.upsert_copy(copy)
                return copy
            link = self._mint(copy.host, copy.id)
            size = probe_range(self.client, link.url, link.headers)
            if not size or (record.size and size != record.size):
                raise Transient("size mismatch or unavailable")
            record.size = copy.size = size
            if not record.sample_hash:
                windows = sample_windows_from_http(self.client, link.url, size, link.headers)
                record.sample_hash = sample_hash(*windows)
            elif not self._sample_ok(record, link):
                copy.status = REPAIR_FAILED
                copy.error = "sample mismatch"
                record.upsert_copy(copy)
                return copy
            copy.status = OK
            copy.missing_hits = 0
            copy.last_ok = iso()
            copy.next_check = add_days(iso(), self.config.check_interval_days)
            copy.error = None
            copy.fingerprint = link.fingerprint
        except NotFound as exc:
            self._link_cache.pop((copy.host, copy.id), None)
            copy.missing_hits += 1
            confirmed = exc.status_code == 404 or copy.missing_hits >= 2
            copy.status = MISSING if confirmed else UNKNOWN
            copy.error = f"HTTP {exc.status_code} confirmed" if confirmed else "HTTP 410 awaiting confirmation"
            if copy.status == MISSING:
                copy.next_check = iso()
        except Exception as exc:
            self._link_cache.pop((copy.host, copy.id), None)
            copy.missing_hits = 0
            copy.status = UNKNOWN
            copy.error = f"verification unavailable ({type(exc).__name__})"
            if record.readable(copy) and copy.host == "vikingfile" and isinstance(exc, Challenge):
                try:
                    info = get_adapter(copy.host, self.config).exists(copy.id)
                    if info and info.get("hash") == copy.id and int(info.get("size", -1)) == record.size:
                        copy.error = "VikingFile confirms presence and size; download blocked"
                except Exception:
                    pass  # Metadata cannot establish readability or deletion.
        record.upsert_copy(copy)
        progress.echo(f"[{copy.host}] check: {copy.status}")
        return copy

    # ------------------------------------------------------------------
    # Repair
    # ------------------------------------------------------------------

    def repair_file(self, record: FileRecord, hosts: Iterable[str] | None = None) -> FileRecord:
        record.configure(self.config.policy)
        targets = list(hosts) if hosts else self.config.enabled_hosts()
        terminal = terminal_loss(record)
        if terminal or record.size <= 0:
            if terminal:
                for c in record.copies:
                    if record.active(c):
                        c.status = LOST
            if record.size <= 0 and "size unknown; cannot repair" not in record.notes:
                record.notes = (record.notes + " size unknown; cannot repair").strip()
            self.ledger.save(record, self.changes_dir)
            return record
        if not record.ok_count:
            return record
        targets = [(h, n) for h, n in record.slots(targets) if can_upload(record.copy_for(h, n))]
        targets.sort(key=lambda t: record.policy.get(t[0]) == "write_only")
        if not targets or not record.needs_repair:
            return record
        for host, slot in targets:
            if self.deadline and time.monotonic() >= self.deadline:
                break
            if not record.needs_repair:
                break
            # Prefer the surviving sibling, then fall back to another readable host.
            candidates = sorted(record.ok_copies,
                                key=lambda c: (c.host == host, c.last_ok or ""), reverse=True)
            for candidate in candidates:
                self.check_copy(record, candidate)
                self.ledger.save(record, self.changes_dir)
                if candidate.status == OK:
                    source_link = self._mint(candidate.host, candidate.id)
                    break
            else:
                return record
            copy = record.copy_for(host, slot) or Copy(host=host, slot=slot, id="")
            copy.id = copy.url = ""
            copy.missing_hits = 0
            copy.status = REPAIR_FAILED
            record.upsert_copy(copy)
            self._parts = (0, 0)
            try:
                adapter = get_adapter(host, self.config)
                restored = False
                if not copy.part_cursor:
                    copy.part_cursor = checkpoint(record, copy)
                    restored = bool(copy.part_cursor)
                    if restored:
                        print(f"Restored encrypted checkpoint for {copy.label}", flush=True)
                for attempt in range(3):
                    source = HttpSource(self.client, source_link.url, record.size, source_link.headers,
                                        workers=self.config.upload_workers)
                    try:
                        result = self._do_upload(record, copy, adapter, source, record.size)
                        break
                    except (Challenge, Transient, NotFound, UploadError, httpx.TransportError) as exc:
                        done, total = self._parts
                        if attempt >= 2 or (self.deadline and time.monotonic() >= self.deadline):
                            raise
                        if restored and isinstance(exc, SessionExpired):
                            restored = False
                            print("::warning::Restored session expired, restarting cleanly", flush=True)
                            continue
                        if done >= total:
                            raise
                        if (host == "zerofs" and isinstance(exc, PartSessionGone)
                                and os.getenv("FILEEVER_ZEROFS_FAILOVER") == "1"
                                and adapter.cfg.get("bucket_code") == "e3"):
                            # _do_upload cleared the rejected session. Never mix regions' ETags.
                            adapter.cfg = {**adapter.cfg, "bucket_code": "e4"}
                            print("::warning::ZeroFS multipart session gone, restarting once in e4",
                                  file=sys.stderr, flush=True)
                        elif not copy.part_cursor and not isinstance(exc, SourceReadError):
                            raise
                        if attempt:
                            time.sleep(20)
                        # Refresh the signed source URL on the browser's owner thread.
                        self._link_cache.pop((candidate.host, candidate.id), None)
                        self.check_copy(record, candidate)
                        if candidate.status != OK:
                            raise
                        source_link = self._mint(candidate.host, candidate.id)
            except Exception as exc:
                done, total = self._parts
                stage = "init" if not total else "complete" if done == total else "transfer"
                if isinstance(exc, SourceReadError):
                    stage = "download"
                # Never persist exception bodies, presigned URLs or upload credentials.
                code = re.search(r"\bHTTP ([1-5]\d\d)\b", str(exc).split(":", 1)[0])
                error = f"upload failed ({type(exc).__name__}) stage={stage} parts={done}/{total}"
                if code:
                    error += f" HTTP={code[1]}"
                part = re.match(r"(?:ZeroFS|Buzzheavier|VikingFile) part (\d+) ", str(exc))
                if part:
                    error += f" part={part[1]}"
                if self.deadline:
                    print(f"::warning::{host} slot {slot}: {error}", file=sys.stderr, flush=True)
                self._set_copy(record, host, slot=slot, status=REPAIR_FAILED, error=error)
                copy.next_check = iso(utcnow() + timedelta(hours=4))
                self.ledger.save(record, self.changes_dir)
                continue
            self._finish_upload(record, copy, result)
            if self.on_replica:
                self.on_replica(record)
        return record

    def recheck_unknown(self, records, host=None):
        """Verify existing IDs only. Never allocate or upload a replacement."""
        checked = 0
        for record in records:
            for copy in list(record.copies):
                if (copy.status != UNKNOWN or not checkable(record, copy)
                        or copy.pending_id or (host and host != copy.host)
                        or (record.sample_hash or "").startswith("v2:")):
                    continue
                if self.deadline and time.monotonic() >= self.deadline:
                    return checked
                self._link_cache.pop((copy.host, copy.id), None)
                self.check_copy(record, copy)
                if copy.status == UNKNOWN and copy.missing_hits == 1:
                    self.check_copy(record, copy)
                self.ledger.save(record)
                checked += 1
                print(f"{record.key} {copy.label}: recheck {copy.status}", flush=True)
        return checked

    def _verify_pending(self, record: FileRecord, copy: Copy) -> Copy:
        """Finish verification of a replacement left by an older release."""
        copy.next_refresh = add_days(iso(), 1)
        pending = Copy(host=copy.host, slot=copy.slot, id=copy.pending_id,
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

    def sync(self, keys: Iterable[str], host: str | None = None, *, verify_only: bool = False, patrol_only: bool = False) -> list[FileRecord]:
        changed: list[FileRecord] = []
        for key in keys:
            record = self.ledger.load(key)
            if not record:
                raise ValueError("planned record missing from ledger")
            before = record.to_dict()
            manual_before = record.needs_manual_recovery
            inspected = set()
            standby = {c.label for c in record.copies if record.readable(c) and c.status == UNKNOWN and not c.missing_hits}
            targets = [h for h in self.config.enabled_hosts() if not host or host == h]
            for copy in list(record.copies):
                if copy.host not in targets or not record.active(copy) or not copy.id or copy.status in (SUPERSEDED, LOST):
                    continue
                if verify_only:
                    if checkable(record, copy):
                        inspected.add(copy.label)
                        self.check_copy(record, copy)
                    continue
                if record.readable(copy) and copy.pending_id and _due(copy.next_refresh):
                    standby.discard(copy.label)
                    self._verify_pending(record, copy)
                elif checkable(record, copy) and _due(copy.next_check):
                    inspected.add(copy.label)
                    standby.discard(copy.label)
                    self.check_copy(record, copy)
                    # Confirm a new 410 with a fresh page before repairing in this run.
                    if copy.status == UNKNOWN and copy.missing_hits == 1:
                        self.check_copy(record, copy)
            if targets and record.needs_repair and not (verify_only or patrol_only):
                self.repair_file(record, targets)
                # The host filter restricts writes, not the verified sources
                # available to this runner. Other jobs cannot share live URLs.
                waiting = [(h, n) for h, n in record.slots(targets)
                           if can_upload(record.copy_for(h, n))]
                if waiting and not record.ok_count:
                    for copy in record.copies:
                        if copy.label in standby and copy.id and copy.status == UNKNOWN:
                            self.check_copy(record, copy)
                            if copy.status == OK:
                                self.repair_file(record, targets)
                                break
                    # A fresh isolated runner may have just one seed. Give
                    # transient verification failures one more chance after
                    # trying all siblings. Never retry a loss or a mismatch.
                    if not record.ok_count and self.deadline and time.monotonic() + 120 < self.deadline:
                        retry = next((c for c in record.copies
                                      if record.active(c) and record.readable(c) and c.id
                                      and c.status == UNKNOWN and not c.missing_hits
                                      and (c.error or "").startswith("verification unavailable")), None)
                        if retry:
                            time.sleep(10)
                            self.check_copy(record, retry)
                            if retry.status == OK:
                                self.repair_file(record, targets)
                    if not record.ok_count:
                        for h, n in waiting:
                            target = record.copy_for(h, n)
                            if target and not target.id and can_upload(target):
                                target.error = "source unavailable; upload not started"
                            if self.deadline:
                                print(f"::warning::{h} slot {n}: no verified source on this runner; "
                                      "upload not started", file=sys.stderr, flush=True)
            # On confirmed loss, refresh the other listings even if their daily
            # checks are not due yet. Never use them as byte sources.
            if not manual_before and record.needs_manual_recovery:
                for copy in record.copies:
                    if (copy.label not in inspected and not record.readable(copy)
                            and checkable(record, copy)):
                        self.check_copy(record, copy)
            if record.needs_repair:
                critical_retry = iso(utcnow() + timedelta(hours=4))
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

