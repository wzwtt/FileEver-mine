from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
from pathlib import Path

from .anon import ledger_name
from .browser import BrowserMinter
from .config import load_config
from .ledger import Ledger
from .models import OK
from .queue import due_copies, due_keys, files_needing_repair, plan_batches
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
        "name": ledger_name(record.name),
        "size": record.size,
        "copies": [{"host": c.host, "slot": c.slot, "status": c.status, "id": c.id, "url": c.url, "error": c.error} for c in record.copies],
    }
    _print(data, args.json)
    return 0 if any(c.id for c in record.copies) else 1


def _select_copies(records, args):
    items = []
    for record in records:
        for copy in record.copies:
            if args.host and copy.host != args.host:
                continue
            if args.key and record.key != args.key:
                continue
            if args.due and copy.next_check:
                from .util import is_due
                if not is_due(copy.next_check):
                    continue
            if not copy.id or copy.status in ("superseded", "lost"):
                continue
            if args.keepalive and copy.status not in (OK, "present", "unknown"):
                continue
            items.append((record, copy))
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
        "name": ledger_name(record.name),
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
    records = ledger.all()
    items = _select_copies(records, args)
    results = []
    with FileEverService(config, ledger, changes_dir=args.changes_dir) as service:
        for record, copy in items:
            service.check_copy(record, copy)
            ledger.save(record, service.changes_dir)
            results.append({"key": record.key, "host": copy.host, "slot": copy.slot, "id": copy.id, "status": copy.status, "error": copy.error})
    ledger.rebuild_manifest()
    _print({"checked": len(results), "results": results} if args.json else f"checked {len(results)} copies", args.json)
    return 0


def cmd_keepalive(args) -> int:
    config = _config(args)
    ledger = _ledger(config, args)
    args.keepalive = True
    items = _select_copies(ledger.all(), args)
    results = []
    with FileEverService(config, ledger, changes_dir=args.changes_dir) as service:
        for record, copy in items:
            service.keepalive_copy(record, copy)
            ledger.save(record, service.changes_dir)
            results.append({"key": record.key, "host": copy.host, "slot": copy.slot, "id": copy.id, "status": copy.status, "error": copy.error})
    ledger.rebuild_manifest()
    _print({"kept_alive": len(results), "results": results} if args.json else f"keepalive {len(results)} copies", args.json)
    return 0


def cmd_repair(args) -> int:
    config = _config(args)
    ledger = _ledger(config, args)
    records = ledger.all()
    if args.key:
        records = [r for r in records if r.key == args.key]
    else:
        records = files_needing_repair(records)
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
            c.id and c.host in enabled and (not args.host or c.host == args.host)
            and c.status not in ("missing", "lost", "superseded") for c in r.copies)]
    return due_keys(records, host=args.host, enabled=enabled)


def cmd_sync(args) -> int:
    config = _config(args)
    ledger = _ledger(config, args)
    if args.key:
        keys = [args.key]
    elif args.batch_file:
        payload = json.loads(Path(args.batch_file).read_text(encoding="utf-8"))
        keys = payload.get("keys") if isinstance(payload, dict) else payload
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


def health_row(record):
    return {"key": record.key, "ok": record.ok_count, "quorum": record.quorum,
            "policy": record.policy,
            "write_only_present": [c.label for c in record.copies if c.status == "present"],
            "copies": {c.label: c.status for c in record.copies},
            "present_but_blocked": [c.host for c in record.copies if c.error and c.error.startswith("VikingFile confirms")],
            "refresh_pending": [c.label for c in record.copies if c.pending_id or (c.status == OK and c.error)]}


def report_health(records):
    degraded = [r for r in records if r.needs_repair]
    below = sum(r.ok_count < r.quorum for r in records)
    critical = sum(r.ok_count == 0 for r in records)
    summary = (f"{len(records)} files, {below} below quorum, {len(degraded)} incomplete, "
               f"{critical} with no verified copy")
    print(("::error::" if degraded else "") + summary)
    rows = [health_row(r) for r in records if r.needs_repair or any(c.error or c.pending_id for c in r.copies)]
    for row in rows[:100]:
        print(json.dumps(row))
    if path := os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(path, "a", encoding="utf-8") as output:
            print("### FileEver health", summary, sep="\n\n", file=output)
            for row in rows[:100]:
                print("    " + json.dumps(row), file=output)
    return 1 if degraded else 0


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
    print(f"\n{len(records)} files; manifest: {ledger.manifest_path}")
    return 0


def cmd_plan(args) -> int:
    config = _config(args)
    ledger = _ledger(config, args)
    keys = selected_keys(ledger, config, args)
    if args.limit:
        keys = keys[: args.limit]
    batches = plan_batches(keys, args.batch_size or config.batch_size)
    out_dir = Path(args.batches_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    for index, batch in enumerate(batches, 1):
        (out_dir / f"batch-{index}.json").write_text(
            json.dumps({"index": index, "keys": batch}, indent=2, ensure_ascii=False),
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
    p.add_argument("--hosts", default=None, help="Comma-separated hosts")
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

    for name, func in (("check", cmd_check), ("keepalive", cmd_keepalive)):
        p = sub.add_parser(name, help="Check or keep-alive copies")
        p.add_argument("--key", default=None)
        p.add_argument("--host", default=None)
        p.add_argument("--due", action="store_true")
        p.add_argument("--keepalive", action="store_true", help=argparse.SUPPRESS)
        p.add_argument("--limit", type=int, default=None)
        p.add_argument("--changes-dir", default=None)
        p.add_argument("--json", action="store_true")
        p.set_defaults(func=func)

    p = sub.add_parser("repair", help="Recreate missing copies from a healthy source")
    p.add_argument("--key", default=None)
    p.add_argument("--hosts", default=None)
    p.add_argument("--limit", type=int, default=None)
    p.add_argument("--changes-dir", default=None)
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_repair)

    p = sub.add_parser("sync", help="Process due checks, refreshes and repairs")
    p.add_argument("--key", default=None)
    p.add_argument("--batch-file", default=None)
    p.add_argument("--host", default=None)
    p.add_argument("--limit", type=int, default=None)
    p.add_argument("--changes-dir", default=None)
    p.add_argument("--json", action="store_true")
    p.add_argument("--verify-only", action="store_true", help="Force checks without uploading or refreshing")
    p.set_defaults(func=cmd_sync)

    p = sub.add_parser("status", help="Show ledger status")
    p.add_argument("--json", action="store_true")
    p.add_argument("--health", action="store_true", help="Report health without filenames, exit 1 below quorum")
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
    from .progress import set_quiet
    set_quiet(bool(getattr(args, "json", False)))
    try:
        return int(args.func(args) or 0)
    except KeyboardInterrupt:
        return 130
    except Exception as exc:  # noqa: BLE001 - CLI boundary
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())

