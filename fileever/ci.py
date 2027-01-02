"""Isolated Actions work. A worker owns one file on one provider."""
from __future__ import annotations

import hashlib
import json
import os
import random
import subprocess
import sys
import tempfile
import time
from datetime import timedelta
from pathlib import Path

from .cli import managed_records, report_health
from .config import load_config
from .ledger import Ledger
from .models import OK, PRESENT, UNKNOWN
from .queue import can_upload, checkable
from .service import FileEverService
from .util import is_due, parse_iso, utcnow


def zero_paused(records, now):
    failures = [parse_iso(c.last_checked) for r in records for c in r.copies
                if c.host == "zerofs" and c.last_checked and not c.id
                and (c.error or "").startswith("upload failed (PartSessionGone)")]
    return sum(bool(t and now - t < timedelta(hours=24)) for t in failures) >= 2


def plan(records, policy, host="", verify=False, limit=200, now=None):
    if host and host not in policy:
        raise ValueError("Unknown or disabled provider")
    now = now or utcnow()
    paused = zero_paused(records, now)
    jobs = []
    for r in records:
        for h, mode in policy.items():
            if host and host != h:
                continue
            copies = [c for c in r.copies if c.host == h and checkable(r, c)]
            patrol = any(verify or c.status == UNKNOWN or is_due(c.next_check, now)
                         or (c.pending_id and is_due(c.next_refresh, now)) for c in copies)
            repair = not verify and r.ok_count and any(
                can_upload(r.copy_for(h, slot), now) for _, slot in r.slots([h], now))
            # A single readable ID must first be replicated. Never compete for
            # its bandwidth with a write-only mirror in the same plan.
            allowed = not verify and (mode == "read_write" or r.ok_count >= 2)
            if not patrol and not (allowed and repair):
                continue
            priority = (mode != "read_write", min(r.ok_count, 2), not repair,
                        min((c.last_checked or "" for c in r.copies if c.host == h), default=""), r.key)
            scope = hashlib.sha256(json.dumps([[r.key], h]).encode()).hexdigest()
            job = dict(key=r.key, host=h, mode="verify" if verify else "sync" if allowed else "patrol",
                       cache=scope if r.size >= 1024**3 and allowed else "")
            jobs.append((priority, job, patrol))
    result, selected = [], set()
    zero_used = False
    for _, job, patrol in sorted(jobs, key=lambda j: j[0]):
        if len(result) >= 256:
            break
        if job["key"] not in selected and limit and len(selected) >= limit:
            continue
        if job["host"] == "zerofs" and job["mode"] == "sync":
            if paused or zero_used:
                if not patrol:
                    continue
                job.update(mode="patrol", cache="")
            else:
                zero_used = True
        selected.add(job["key"])
        result.append(job)
    return result


def projection(record, host):
    return (record.key, record.size, record.sha256, record.sample_hash, record.created_at,
            record.third_due.get(host), [c.to_dict() for c in record.copies if c.host == host])


def merge_owned(current, expected, incoming, host):
    if not current or projection(current, host) != expected:
        raise ValueError("Concurrent change to file identity or assigned provider")
    if projection(incoming, host)[:3] != expected[:3] or (
            expected[3] and incoming.sample_hash != expected[3]):
        raise ValueError("Transfer identity changed")
    current.sample_hash = incoming.sample_hash
    for c in incoming.copies:
        if c.host == host:
            current.upsert_copy(c)
    if host in incoming.third_due:
        current.third_due[host] = incoming.third_due[host]
    return current


def git(*args, cwd=None):
    return subprocess.run(["git", *args], cwd=cwd, check=True, stdout=subprocess.PIPE,
                          text=True, timeout=90).stdout.strip()


class Publisher:
    """Fast-forward only. Reapply one provider's changes on the latest ledger."""
    def __init__(self, record, host, policy):
        self.host = host
        self.policy = policy
        self.expected = projection(record, host)

    def __call__(self, record):
        for copy in record.copies:
            Ledger.normalize_retry(copy)
        new = projection(record, self.host)
        if new == self.expected:
            return
        for attempt in range(8):
            git("fetch", "--quiet", "--depth=1", "origin", "data")
            with tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp) / "ledger"
                git("worktree", "add", "--quiet", "--detach", str(root), "FETCH_HEAD")
                try:
                    db = Ledger(root, self.policy)
                    current = db.load(record.key)
                    if current and projection(current, self.host) == new:
                        self.expected = new
                        return
                    db.save(merge_owned(current, self.expected, record, self.host))
                    db.rebuild_manifest()
                    git("add", "files", "manifest.json", cwd=root)
                    git("-c", "user.name=fileever-bot", "-c", "user.email=fileever-bot@users.noreply.github.com",
                        "commit", "-qm", f"sync: {self.host} {record.key}", cwd=root)
                    try:
                        git("push", "--quiet", "origin", "HEAD:data", cwd=root)
                    except subprocess.CalledProcessError:
                        if attempt == 7:
                            raise
                    else:
                        self.expected = new
                        return
                finally:
                    git("worktree", "remove", str(root))
            time.sleep(random.uniform(0.3, min(16, 2 ** attempt)))


def gaps(record, host):
    expected = OK if record.policy[host] == "read_write" else PRESENT
    seen = set()
    missing = []
    for _, slot in record.slots([host]):
        c = record.copy_for(host, slot)
        if not c or not c.id or c.status != expected or c.id in seen:
            missing.append(slot)
        else:
            seen.add(c.id)
    return missing


def worker(config, db, records, key, host, mode):
    if host not in config.policy or mode not in ("verify", "patrol", "sync"):
        raise ValueError("Invalid job")
    record = next((r for r in records if r.key == key), None)
    if not record:
        raise ValueError("Planned record no longer managed")
    if host == "zerofs" and mode == "sync" and zero_paused(records, utcnow()):
        print("::warning::ZeroFS paused since planning, checking only")
        mode = "patrol"
    publish = Publisher(record, host, config.policy)
    deadline = time.monotonic() + int(os.getenv("FILEEVER_BATCH_SECONDS", "18900"))
    with FileEverService(config, db) as service:
        service.sync([key], host, verify_only=mode == "verify", patrol_only=True)
    record = db.load(key)
    publish(record)
    for phase in ("before", "after"):
        if phase == "after" and mode != "sync":
            break
        for attempt in range(2):
            if not any(c.host == host and c.status == UNKNOWN and c.id for c in record.copies):
                break
            if time.monotonic() + 100 >= deadline:
                break
            if attempt:
                time.sleep(15)
            with FileEverService(config, db) as service:
                service.recheck_unknown([record], host)
            publish(record)
        if phase == "before" and mode == "sync":
            if config.policy[host] == "write_only" and record.ok_count < 2:
                print("::warning::Postponed mirror until two readable IDs are verified")
                break
            with FileEverService(config, db) as service:
                service.deadline = deadline
                service.on_replica = publish
                service.sync([key], host)
            record = db.load(key)
            publish(record)
    missing = gaps(record, host)
    if missing:
        print(f"::warning::{key} {host} unresolved slots {missing}")
    if record.ok_count == 0 and config.policy[host] == "read_write":
        return report_health([record])
    # An explicit verification fails only for an existing ID it could not confirm.
    bad_check = any(c.host == host and c.id and record.active(c)
                    and c.status not in (OK, PRESENT) for c in record.copies)
    return int(bool(missing) if mode == "sync" else bad_check and mode == "verify")


def main():
    config = load_config()
    db = Ledger(sys.argv[2], config.policy)
    records = managed_records(db.all())
    if sys.argv[1] == "plan":
        jobs = plan(records, config.policy, os.getenv("HOST", ""),
                    os.getenv("VERIFY_ONLY") == "true", int(os.getenv("LIMIT", "200")))
        if zero_paused(records, utcnow()):
            print("::warning::ZeroFS session failures: uploads paused, listing checks remain active")
        with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as output:
            print("jobs=" + json.dumps(jobs, separators=(",", ":")), file=output)
        print(f"Planned {len(jobs)} independent jobs")
        return 0
    if sys.argv[1] == "report":
        return report_health(records, strict=False)
    if sys.argv[1] == "worker":
        return worker(config, db, records, os.environ["FILE_KEY"], os.environ["HOST"], os.environ["MODE"])
    raise ValueError("Unknown action")


if __name__ == "__main__":
    raise SystemExit(main())
