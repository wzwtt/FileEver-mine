from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import sys
from pathlib import Path

from .browser import BrowserMinter
from .config import load_config
from .ledger import Ledger
from .models import OK, PRESENT, UNKNOWN
from .queue import checkable, due_copies, due_keys, files_needing_repair, plan_batches
from .service import FileEverService
from .util import human_size, iso


def _config(args):
    return load_config(args.config)


def _ledger(config, args) -> Ledger:
    root = Path(args.data_dir) if getattr(args, "data_dir", None) else config.data_dir
    ledger = Ledger(root, config.policy)
    ledger.ensure()
    return ledger


def _print(data, as_json: bool = False) -> None:
    if as_json:
        print(json.dumps(data, indent=2, ensure_ascii=False))
        return
    if isinstance(data, dict):
        for key, value in data.items():
            print(f"{key}: {value}")
    else:
        print(data)


def cmd_init(args) -> int:
    config_path = Path(args.config or "config.yml")
    if not config_path.exists():
        example = Path("config.example.yml")
        if example.exists():
            shutil.copyfile(example, config_path)
            print(f"created {config_path} from config.example.yml")
        else:
            print(f"config not found: {config_path}")
    config = load_config(config_path)
    ledger = _ledger(config, args)
    ledger.rebuild_manifest()
    print(f"data dir: {ledger.root}")
    return 0


def cmd_add(args) -> int:
    config = _config(args)
    ledger = _ledger(config, args)
    hosts = [h.strip() for h in args.hosts.split(",") if h.strip()] if args.hosts else None
    with FileEverService(config, ledger, changes_dir=args.changes_dir) as service:
        record = service.add_file(args.path, hosts=hosts, name=args.name, notes=args.notes or "", verify=not args.no_verify)
    data = {
        "key": record.key,
        "name": record.name,
        "size": record.size,
        "copies": [{"host": c.host, "slot": c.slot, "status": c.status, "id": c.id, "url": c.url, "error": c.error} for c in record.copies],
    }
    _print(data, args.json)
    return 0 if record.ok_count or (args.no_verify and any(
        c.id and record.readable(c) and c.status == UNKNOWN for c in record.copies)) else 1


def _select_copies(records, args):
    if args.key:
        records = [r for r in records if r.key == args.key]
    if args.due:
        items = due_copies(records, host=args.host)
    else:
        items = [(r, c) for r in records for c in r.copies
                 if checkable(r, c) and (not args.host or c.host == args.host)]
    if args.limit:
        items = items[: args.limit]
    return items


def cmd_adopt(args) -> int:
    config = _config(args)
    ledger = _ledger(config, args)
    with FileEverService(config, ledger, changes_dir=args.changes_dir) as service:
        record = service.adopt(
            args.host,
            args.id,
            name=args.name,
            size=args.size,
            repair=args.repair,
        )
    data = {
        "key": record.key,
        "name": record.name,
        "size": record.size,
        "copies": [{"host": c.host, "slot": c.slot, "status": c.status, "id": c.id, "url": c.url, "error": c.error} for c in record.copies],
    }
    ledger.rebuild_manifest()
    _print(data, args.json)
    return 0 if any(c.id for c in record.copies) else 1


def cmd_adopt_links(args) -> int:
    config = _config(args)
    ledger = _ledger(config, args)
    raw = Path(args.file).read_text(encoding="utf-8").splitlines()
    entries: list[tuple[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for line in raw:
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        host, file_id = _parse_link(line, args.host)
        if not host or not file_id:
            continue
        key = (host, file_id)
        if key in seen:
            continue
        seen.add(key)
        entries.append(key)
    if args.limit:
        entries = entries[: args.limit]

    results = []
    with FileEverService(config, ledger, changes_dir=args.changes_dir) as service:
        for host, file_id in entries:
            try:
                record = service.adopt(host, file_id, repair=args.repair)
                results.append({
                    "host": host,
                    "id": file_id,
                    "key": record.key,
                    "status": next(c.status for c in record.copies if c.host == host and c.id == file_id),
                    "copies": record.ok_count,
                })
            except Exception as exc:  # noqa: BLE001 - one bad link should not stop the rest
                results.append({"host": host, "id": file_id, "status": "error", "error": str(exc)})
    ledger.rebuild_manifest()
    _print({"adopted": sum(1 for r in results if r["status"] in ("ok", "present")), "results": results}, args.json)
    return 0


def _parse_link(line: str, default_host: str | None) -> tuple[str | None, str | None]:
    import re
    patterns = (
        ("buzzheavier", r"(?:buzzheavier\.com|bzzhr\.to)/([A-Za-z0-9]{8,16})"),
        ("zerofs", r"zerofs\.link/f/([A-Za-z0-9]+)"),
        ("vikingfile", r"vikingfile\.com/f/([A-Za-z0-9]+)"),
    )
    for host, pattern in patterns:
        match = re.search(pattern, line)
        if match:
            return host, match.group(1)
    cleaned = re.sub(r"[^A-Za-z0-9]", "", line)
    if default_host and 8 <= len(cleaned) <= 16:
        return default_host, cleaned
    return None, None


def cmd_check(args) -> int:
    config = _config(args)
    ledger = _ledger(config, args)
    items = _select_copies(managed_records(ledger.all()), args)
    results = []
    with FileEverService(config, ledger, changes_dir=args.changes_dir) as service:
        for record, copy in items:
            service.check_copy(record, copy)
            ledger.save(record, service.changes_dir)
            results.append({"key": record.key, "host": copy.host, "slot": copy.slot,
                            "id": copy.id, "status": copy.status, "error": copy.error})
    ledger.rebuild_manifest()
    label = "checked"  # Listing checks cannot establish retention.
    _print({label: len(results), "results": results} if args.json else f"{label} {len(results)} copies", args.json)
    return 0


def cmd_repair(args) -> int:
    config = _config(args)
    ledger = _ledger(config, args)
    records = ledger.all()
    if args.key:
        records = [r for r in records if r.key == args.key]
    else:
        records = files_needing_repair(managed_records(records))
    if args.limit:
        records = records[: args.limit]
    results = []
    hosts = [h.strip() for h in args.hosts.split(",") if h.strip()] if args.hosts else None
    with FileEverService(config, ledger, changes_dir=args.changes_dir) as service:
        for record in records:
            service.repair_file(record, hosts=hosts)
            results.append({"key": record.key, "ok": record.ok_count, "quorum": record.quorum, "status": [(c.label, c.status, c.error) for c in record.copies]})
    ledger.rebuild_manifest()
    _print({"repaired": len(results), "results": results} if args.json else f"repair attempted for {len(results)} files", args.json)
    return 0


def managed_records(records):
    path = Path(".fileever-ignore")
    if not path.is_file():
        return records
    excluded = set(path.read_text(encoding="utf-8-sig").split())
    return [r for r in records if r.key not in excluded]


def selected_keys(ledger, config, args):
    records = managed_records(ledger.all())
    enabled = config.enabled_hosts()
    if args.verify_only:
        return [r.key for r in records if any(
            checkable(r, c) and c.host in enabled and (not args.host or c.host == args.host) for c in r.copies)]
    return due_keys(records, host=args.host, enabled=enabled)


def cmd_sync(args) -> int:
    config = _config(args)
    ledger = _ledger(config, args)
    if args.key:
        keys = [args.key]
    elif args.batch_file:
        payload = json.loads(Path(args.batch_file).read_text(encoding="utf-8"))
        keys = payload.get("keys") if isinstance(payload, dict) else payload
        if isinstance(payload, dict) and payload.get("target"):
            target = payload["target"]
            if target not in config.enabled_hosts() or args.host or args.verify_only or len(keys) != 1:
                raise ValueError("Invalid isolated transfer batch")
            args.host = target
            if args.changes_dir:
                args.changes_dir = str(Path(args.changes_dir) / target)
    else:
        keys = selected_keys(ledger, config, args)
    if args.limit:
        keys = keys[: args.limit]
    with FileEverService(config, ledger, changes_dir=args.changes_dir) as service:
        changed = service.sync(keys, host=args.host, verify_only=args.verify_only)
    health = [health_row(record) for key in keys if (record := ledger.load(key))]
    data = {"processed": len(keys), "changed": [r.key for r in changed], "health": health}
    _print(data if args.json else f"processed {len(keys)} files, changed {len(changed)}", args.json)
    return 0


def manual_links(record):
    """Only trusted public listing URLs, never cached direct links or tokens."""
    if not record.needs_manual_recovery:
        return {}
    return {c.host: FileEverService._public_url(c.host, c.id)
            for c in record.copies if c.status == PRESENT and record.active(c)
            and record.policy[c.host] == "write_only" and re.fullmatch(r"[A-Za-z0-9_-]+", c.id)}


def health_row(record):
    return {"key": record.key, "ok": record.ok_count, "quorum": record.quorum,
            "policy": record.policy,
            "waiting_thirds": record.waiting_thirds,
            "manual_recovery": record.needs_manual_recovery,
            "manual_links": manual_links(record),
            "write_only_present": [c.label for c in record.copies if c.status == "present"],
            "copies": {c.label: c.status for c in record.copies},
            "blocked_uploads": [c.label for c in record.copies
                                if c.error == "source unavailable; upload not started"],
            "failures": {c.label: c.error for c in record.copies if c.error and c.error.startswith("upload failed (")
                         and re.fullmatch(r"upload failed \([A-Za-z]+\)(?: stage=[a-z]+ parts=\d+/\d+(?: HTTP=\d{3})?(?: part=\d+)?)?", c.error)},
            "present_but_blocked": [c.host for c in record.copies if c.error and c.error.startswith("VikingFile confirms")],
            "refresh_pending": [c.label for c in record.copies if c.pending_id or (c.status == OK and c.error)]}


def report_health(records, *, strict=True):
    degraded = [r for r in records if r.needs_repair]
    below = sum(r.ok_count < r.quorum for r in records)
    critical = sum(r.ok_count == 0 for r in records)
    summary = (f"{len(records)} files, {below} below quorum, {len(degraded)} incomplete, "
               f"{critical} with no verified copy")
    failed = bool(critical or (strict and degraded))
    print(("::error::" if failed else "::warning::" if degraded else "") + summary)
    for r in degraded:
        if r.ok_count <= 1:
            level = "error" if not r.ok_count else "warning"
            print(f"::{level}::{r.key} has {r.ok_count} verified readable copies")
    alerts = []
    if degraded:
        alerts.extend(["| Record | Readable | Unconfirmed slots |", "|---|---|---|"])
        for r in degraded[:100]:
            slots = []
            for host, slot in r.slots(r.policy):
                c = r.copy_for(host, slot)
                expected = OK if r.policy[host] == "read_write" else PRESENT
                if not c or not c.id or c.status != expected:
                    slots.append(f"{host}#{slot} ({c.status if c else 'absent'})")
            alerts.append(f"| {r.key} | {r.ok_count}/{r.quorum} | {', '.join(slots)} |")
        alerts.append("")
    for r in degraded:
        if not r.needs_manual_recovery:
            continue
        key = re.sub(r"[^a-zA-Z0-9_-]", "_", r.key)
        reason = "三份可读副本均已丢失" if r.lost_triples else "现有可读副本均已丢失"
        links = manual_links(r)
        action = ("请从下列页面手动下载原文件，再用 FileEver 上传。仅确认页面存在，下载未验证。"
                  if links else "没有确认存在的其他平台链接，请使用本地原文件重新上传。")
        title = f"{key} {reason}，需要人工转存"
        print(f"::error title=FileEver::{title}。{action} " + " ".join(links.values()))
        alerts.extend([f"### {title}", action, ""])
        alerts.extend(f"- [{host}]({url})" for host, url in links.items())
        alerts.append("")
    rows = [health_row(r) for r in records if r.needs_repair or any(c.error or c.pending_id for c in r.copies)]
    for row in rows[:100]:
        print(json.dumps(row))
    if path := os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(path, "a", encoding="utf-8") as output:
            print("### FileEver health", summary, sep="\n\n", file=output)
            if alerts:
                print("\n".join(alerts), file=output)
            for row in rows[:100]:
                print("    " + json.dumps(row), file=output)
    return 1 if failed else 0


def cmd_recheck(args):
    config = _config(args)
    ledger = _ledger(config, args)
    with FileEverService(config, ledger) as service:
        checked = service.recheck_unknown(managed_records(ledger.all()), args.host)
    if checked:
        ledger.rebuild_manifest()
    print(f"Rechecked {checked} existing IDs without uploading")
    return 0


def cmd_status(args) -> int:
    config = _config(args)
    ledger = _ledger(config, args)
    records = ledger.all()
    if args.health:
        return report_health(managed_records(records))
    if args.json:
        _print([
            {
                "key": r.key,
                "name": r.name,
                "size": r.size,
                "ok": r.ok_count,
                "quorum": r.quorum,
                "waiting_thirds": r.waiting_thirds,
                "manual_links": manual_links(r),
                "policy": r.policy,
                "complete": not r.needs_repair,
                "copies": [{"host": c.host, "slot": c.slot, "status": c.status, "last_ok": c.last_ok, "error": c.error} for c in r.copies],
            }
            for r in records
        ], True)
        return 0
    print(f"{'KEY':<20} {'SIZE':>10} {'OK':>3} {'COPIES'}")
    for r in records:
        copies = ", ".join(f"{c.label}:{c.status}" for c in r.copies)
        print(f"{r.key:<20} {human_size(r.size):>10} {r.ok_count}/{r.quorum} {copies}")
        for host, date in r.waiting_thirds.items():
            print(f"  {host} #3 due {date}")
    print(f"\n{len(records)} files; manifest: {ledger.manifest_path}")
    return 0


def cmd_plan(args) -> int:
    config = _config(args)
    ledger = _ledger(config, args)
    keys = selected_keys(ledger, config, args)
    if args.limit:
        keys = keys[: args.limit]
    isolated = {}
    if not args.verify_only:
        for key in keys:
            record = ledger.load(key)
            if not record or record.size < 1024**3:
                continue
            hosts = [h for h in config.enabled_hosts() if not args.host or args.host == h]
            # A routine check can turn into a full upload after a 404.
            # Reserve an independent budget before discovering the loss.
            isolated[key] = [h for h in hosts if due_keys([record], host=h, enabled=hosts)]
    batches = []
    for batch in plan_batches(keys, args.batch_size or config.batch_size, isolated=isolated):
        targets = isolated.get(batch[0], [])
        if len(targets) > 1:
            batches.extend((batch, target) for target in targets)
        else:
            batches.append((batch, None))
    # Leave excess work due for the next run. Never truncate a file mid-group.
    if len(batches) > 256:
        cutoff = 256
        while cutoff and batches[cutoff - 1][0] == batches[256][0]:
            cutoff -= 1
        batches = batches[:cutoff]
    out_dir = Path(args.batches_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    for index, (batch, target) in enumerate(batches, 1):
        (out_dir / f"batch-{index}.json").write_text(
            json.dumps({"index": index, "keys": batch, "target": target, "scope": (target or args.host or isolated[batch[0]][0]) if isolated.get(batch[0]) else None}, indent=2, ensure_ascii=False),
            encoding="utf-8",
        )
    payload = {"keys": len(keys), "batches": len(batches), "indices": list(range(1, len(batches) + 1))}
    print(json.dumps(payload))
    return 0


def cmd_merge(args) -> int:
    config = _config(args)
    ledger = _ledger(config, args)
    count = ledger.merge_changes(args.changes_dir)
    ledger.rebuild_manifest()
    print(json.dumps({"merged": count}))
    return 0


def cmd_mint(args) -> int:
    config = _config(args)
    minter = BrowserMinter(config)
    try:
        minter.start()
        link = minter.mint(args.host, args.file_id)
        print(json.dumps({
            "host": link.host,
            "file_id": link.file_id,
            "url": link.url,
            "name": link.name,
            "size": link.size,
            "fingerprint": link.fingerprint,
            "headers": sorted(link.headers.keys()),
        }, indent=2, ensure_ascii=False))
    finally:
        minter.stop()
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="fileever", description="Multi-host file copies with browser-assisted direct links.")
    parser.add_argument("--config", default=None, help="Path to config.yml")
    parser.add_argument("--data-dir", default=None, help="Override data directory")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("init", help="Create config/data and manifest")
    p.set_defaults(func=cmd_init)

    p = sub.add_parser("add", help="Add a local file and upload it")
    p.add_argument("path")
    p.add_argument("--name", default=None)
    p.add_argument("--host", "--hosts", dest="hosts", help="Single readable seed host")
    p.add_argument("--notes", default="")
    p.add_argument("--no-verify", action="store_true", help="Skip the browser readability check")
    p.add_argument("--changes-dir", default=None)
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_add)

    p = sub.add_parser("adopt", help="Register an existing host file and optionally fill other hosts")
    p.add_argument("--host", required=True, choices=["buzzheavier", "zerofs", "vikingfile"])
    p.add_argument("--id", required=True, dest="id")
    p.add_argument("--name", default=None)
    p.add_argument("--size", type=int, default=None)
    p.add_argument("--repair", action="store_true")
    p.add_argument("--changes-dir", default=None)
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_adopt)

    p = sub.add_parser("adopt-links", help="Adopt many existing host links from a text file")
    p.add_argument("--file", required=True)
    p.add_argument("--host", default=None, choices=["buzzheavier", "zerofs", "vikingfile"])
    p.add_argument("--repair", action="store_true")
    p.add_argument("--limit", type=int, default=None)
    p.add_argument("--changes-dir", default=None)
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_adopt_links)

    for name in ("check", "keepalive"):
        p = sub.add_parser(name, help="Check or keep-alive copies")
        p.add_argument("--key", default=None)
        p.add_argument("--host", default=None)
        p.add_argument("--due", action="store_true")
        p.add_argument("--limit", type=int, default=None)
        p.add_argument("--changes-dir", default=None)
        p.add_argument("--json", action="store_true")
        p.set_defaults(func=cmd_check)

    p = sub.add_parser("repair", help="Recreate missing copies from a healthy source")
    p.add_argument("--key", default=None)
    p.add_argument("--hosts", default=None)
    p.add_argument("--limit", type=int, default=None)
    p.add_argument("--changes-dir", default=None)
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_repair)

    p = sub.add_parser("sync", help="Process due checks and repairs")
    p.add_argument("--key", default=None)
    p.add_argument("--batch-file", default=None)
    p.add_argument("--host", default=None)
    p.add_argument("--limit", type=int, default=None)
    p.add_argument("--changes-dir", default=None)
    p.add_argument("--json", action="store_true")
    p.add_argument("--verify-only", action="store_true", help="Force checks without uploading or refreshing")
    p.set_defaults(func=cmd_sync)

    p = sub.add_parser("recheck", help="Verify unknown existing IDs without uploading")
    p.add_argument("--host", default=None)
    p.set_defaults(func=cmd_recheck)

    p = sub.add_parser("status", help="Show ledger status")
    p.add_argument("--json", action="store_true")
    p.add_argument("--health", action="store_true", help="Report health without filenames, exit 1 for incomplete replicas")
    p.set_defaults(func=cmd_status)

    p = sub.add_parser("plan", help="Build due batches for Actions matrix")
    p.add_argument("--host", default=None)
    p.add_argument("--limit", type=int, default=None)
    p.add_argument("--batch-size", type=int, default=None)
    p.add_argument("--batches-dir", default="batches")
    p.add_argument("--verify-only", action="store_true", help="Force checks without uploading or refreshing")
    p.set_defaults(func=cmd_plan)

    p = sub.add_parser("merge", help="Merge per-file changes into the data ledger")
    p.add_argument("--changes-dir", required=True)
    p.set_defaults(func=cmd_merge)

    p = sub.add_parser("mint", help="Debug: mint a direct link without downloading")
    p.add_argument("host", choices=["buzzheavier", "zerofs", "vikingfile"])
    p.add_argument("file_id")
    p.set_defaults(func=cmd_mint)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    from .progress import is_quiet, set_quiet
    previous = is_quiet()
    set_quiet(bool(getattr(args, "json", False)))
    try:
        return int(args.func(args) or 0)
    except KeyboardInterrupt:
        return 130
    except Exception as exc:  # noqa: BLE001 - CLI boundary
        print(f"error: {exc}", file=sys.stderr)
        return 1
    finally:
        set_quiet(previous)


if __name__ == "__main__":
    raise SystemExit(main())

