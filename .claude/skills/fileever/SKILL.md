---
name: FileEver
description: Operate FileEver — multi-host file backups (Buzzheavier/ZeroFS/VikingFile) with browser-assisted direct links. Use when the user wants to back up files, adopt existing host links, check/repair copies, debug direct links, or asks how FileEver / this repository works.
---

# FileEver operations

FileEver keeps peer copies of files on three free hosts (Buzzheavier, ZeroFS,
VikingFile) with a JSON ledger on a `data` git branch. A GitHub Actions robot
checks due links and repairs missing slots every 6 h. Local add uploads one
seed. Keep two Buzzheavier links initially, add the third 72 hours after
both pass verification, and keep one listing each on ZeroFS and VikingFile.
Only verified readable links supply repairs. On total readable loss, check
the Actions error and job summary for manual transfer links.

Full manual: `docs/USAGE.md` in the repository. Repo invariants: `AGENTS.md`.

## Hard invariants — never violate

1. One 404 or two consecutive 410 responses mark a link missing. Challenges
   stay unknown. Repair missing slots even when all readable slots are healthy.
2. The browser never downloads file bytes — it only mints direct links.
   Bytes stream via `httpx` Range requests in chunks.
3. Repairs verify a source against the ledger sample hash before upload and
   verify readable targets after upload; mismatches become `repair_failed`.
4. Readability probes use GET+Range (`probe_range`), never HEAD (HEAD is 403
   on some S3-backed links).
5. Never buffer a streamed response body before checking status (a 200
   full-body answer would load the whole file into memory).

## Environment checklist

- Python 3.11+, deps installed (`pip install -r requirements.txt`).
- A system Chrome or Edge exists (Patchright drives it; falls back
  chrome→msedge). On Linux run browser commands under
  `xvfb-run -a -s "-screen 0 1280x1024x24"`, `headless: false`.
- Ledger location: use `--data-dir <dir>` pointing at the `data` branch
  worktree (CI uses `../fileever-data`). Without it commands use `./data`.
- Windows note: several hosts mint links through a real browser window; tell
  the user not to close it.

## Command cookbook

```bash
# one-time
cp config.example.yml config.yml && python -m fileever init
git worktree add ../fileever-data data     # attach the ledger branch

# back up a local file: uploads ONE seed copy, CI replicates
python -m fileever --data-dir ../fileever-data add "path/to/big-file.iso" --json

# interrupted upload? rerun the SAME command — resumes from the last part
python -m fileever --data-dir ../fileever-data add "path/to/big-file.iso"

# files already on a host (no local upload): adopt, optionally fill the rest
python -m fileever --data-dir ../fileever-data adopt --host buzzheavier --id <id> --repair
python -m fileever --data-dir ../fileever-data adopt-links --file links.txt --host buzzheavier --limit 20

# operations
python -m fileever --data-dir ../fileever-data status --json
python -m fileever --data-dir ../fileever-data check --due --limit 20
python -m fileever --data-dir ../fileever-data keepalive --due --limit 20
python -m fileever --data-dir ../fileever-data repair --limit 5
python -m fileever --data-dir ../fileever-data sync --limit 20
python -m fileever --data-dir ../fileever-data mint buzzheavier <file-id>   # debug a link
```

After ledger changes, push them so CI sees them:

```bash
cd ../fileever-data && git add files manifest.json && git commit -S -m "sync" && git push
```

Interpreting copy statuses: `ok` healthy; `unknown` challenge/network — retry
later, never repair on it; `missing` one 404 or two consecutive 410s — repair from a peer;
`repair_failed` upload failed — retries when due, with local resume only.

## Public ledger

Uploads use the supplied filename. A public ledger exposes filenames,
sizes, file IDs, page links and checksums. Anyone with a link may be able
to download the contents. Only upload files suitable for public sharing.

Old aliases cannot be reversed. Legacy keyed samples cannot be verified:
re-add the original file to create a fresh record. Old encrypted upload
sessions are ignored. SHA-256 integrity checks remain enabled.

## Troubleshooting

- `unknown` everywhere → Cloudflare hostility to the IP; retry later, test
  with `mint HOST ID`, consider `FILEEVER_PROXY`.
- "Turnstile did not produce a download link" (ZeroFS/VikingFile) → retry;
  try the other browser `channel`.
- "No usable Chrome/Edge channel" → install a system browser.
- Upload restarted from 0 → host expired the session; the cursor was
  discarded safely, this is expected after long pauses.
- Never "fix" a size mismatch by re-uploading over it; investigate first.
