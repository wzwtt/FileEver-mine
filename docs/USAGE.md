# FileEver Usage Guide

A complete, example-driven manual for FileEver: multi-host file copies with
browser-assisted direct links. For the short version see the
[README](../README.md); this document is the full reference.

---

## 1. What FileEver does

FileEver keeps **peer copies** of every file on three free file hosts:

| Host | Page URL | Upload | Read |
|---|---|---|---|
| Buzzheavier | `buzzheavier.com/<id>` | public API (PATCH parts) | curl_cffi fast path or browser |
| ZeroFS | `zerofs.link/f/<id>/` | public API (presigned PUT) | listing only |
| VikingFile | `vikingfile.com/f/<id>` | public API (presigned PUT) | metadata only |

Each `read_write` host starts with two distinct verified IDs. FileEver
records a per-host UTC deadline in `third_due` when that pair becomes
healthy. The first sync at or after 72 hours adds slot 3. The default
schedule runs every six hours. Until then 2/2 is healthy. Once due, 3/3
is required. Older pairs use the later of the two recorded successful
checks, falling back to the record update time. Rechecks never move the
deadline. A lost third ID is immediately eligible for replacement.

Checks run independently for each slot. Repairs prefer a verified sibling,
then another readable host. A `write_only` host keeps one listing and never
supplies file bytes. Multiple links on a provider share its outage risk.

A real browser (Patchright driving Chrome/Edge) is used **only to mint signed
direct links** — it clears Cloudflare/Turnstile, then hands the URL to a plain
HTTP client. File bytes are streamed in chunks and never pass through the
browser, which is what makes 100 GB files possible without a big disk.

### The lifecycle of a file

```
you (local)                 GitHub Actions (every 6 h, or manual)
───────────                 ───────────────────────────────────
add  ──► 1 seed       ──►   sync: verify seed, add its sibling,
push ledger                 replicate to remaining hosts, repair losses
```

Only one readable seed is uploaded locally. Use the same role configuration
locally and in Actions. The defaults apply without config.yml. Remove old
`add_hosts`, `quorum`, `refresh_interval_days` and `replica_policy: legacy`
settings. Existing IDs are retained when old ledgers are read.

---

## 2. Installation

Requirements: Python 3.11+ and a Chrome or Edge browser (any of Chrome,
Edge; on Linux CI they run under `xvfb-run`).

```bash
git clone https://github.com/wzwtt/FileEver.git
cd FileEver
python -m pip install -r requirements.txt
```

`requirements.txt` installs `httpx`, `PyYAML`, `curl_cffi` and `patchright`.
No API keys are needed — all three hosts work anonymously.

---

## 3. One-time setup

### 3.1 Configuration

```bash
cp config.example.yml config.yml
python -m fileever init        # creates config.yml + data dir + manifest
```

`config.yml` is gitignored. Sensible defaults; you normally change nothing.

### 3.2 The ledger and the `data` branch

The ledger (one JSON file per backed-up file) lives on a dedicated **`data`
branch** so GitHub Actions can read/write it. Create it once:

```bash
git checkout --orphan data
git rm -rf .
mkdir -p files
git commit --allow-empty -m "init data branch"
git push origin data
git checkout main
```

For daily local use, attach a worktree so commands can write directly to that
branch (adjust `..` if your clone lives elsewhere):

```bash
git worktree add ../fileever-data data
```

From now on, pass `--data-dir ../fileever-data` to every command that should
touch the real ledger. (Without it, commands use `./data`, which is fine for
experiments.)

### 3.3 GitHub secrets (all optional)

| Secret | Purpose |
|---|---|
| `BUZZHEAVIER_ACCOUNT_ID` | upload under your Buzzheavier account |
| `VIKINGFILE_USER` | upload under your VikingFile account |
| `FILEEVER_PROXY` | route transfers through a proxy |

### 3.4 Enable the workflow

The sync workflow (`.github/workflows/fileever.yml`) runs on `schedule`
(every 6 h) and `workflow_dispatch`. Enable Actions in the repository settings;
nothing else to configure.

---

## 4. Use case 1 — back up a large local file

```bash
python -m fileever --data-dir ../fileever-data add "D:\videos\trip-2026.mkv"
```

What happens, step by step:

1. The file is hashed (content-addressed key) and a ledger record is created.
2. It uploads one seed to the first readable host and verifies it.
3. After the ledger is pushed, Actions adds the second readable link and populates the other platforms.
4. The next sync after the 72-hour deadline adds the third readable link.

Example output (abbreviated):

```json
{
  "key": "f_88bcf391e2234301",
  "name": "probe.bin",
  "size": 1024,
  "copies": [
    {"host": "buzzheavier", "slot": 1, "status": "ok", "id": "example1"}
  ]
}
```

Copy statuses you may see:

| Status | Meaning | What happens next |
|---|---|---|
| `ok` | readable, size and samples verified | check again when due |
| `present` | write-only listing confirmed | check metadata only |
| `unknown` | Cloudflare/network got in the way (403/429/5xx, browser failed) | re-checked when due; **never** repaired on this alone |
| `missing` | one HTTP 404 or two consecutive HTTP 410 responses | repaired from a healthy peer |
| `repair_failed` | upload failed or sample mismatched | resume when due if no ID exists, otherwise verify the same ID |
| `superseded` / `lost` | historical / every copy gone | informational only |

### Push the ledger

```bash
cd ../fileever-data
git add files manifest.json
git commit -S -m "add: trip-2026.mkv"
git push
```

That's it. Watch **Actions → FileEver sync** to see the robot fill the
remaining copies (or press *Run workflow* to trigger it immediately).

### Interrupted uploads resume

Rerun the same upload on the same computer and ledger path to resume a
valid session. FileEver stores temporary credentials in the local user cache
(`%LOCALAPPDATA%/FileEver/resume` or `~/.cache/FileEver/resume`). Keep that
directory private. Public records and change artifacts omit upload sessions.

For files of at least 1 GiB, set the optional repository secret
`FILEEVER_RESUME_KEY` to 32 random bytes encoded as 64 hex digits.
Actions caches only authenticated encrypted upload checkpoints. Reuse
requires a matching file, slot and region, a checkpoint under 24 hours old
and a live provider session. Cache loss, key rotation, a hard runner stop
before cache save or an expired session can require a fresh upload.
The key is unrelated to filenames, which remain public.

### Health reporting

`python -m fileever status --health` returns 1 if any required link is unconfirmed.
Each worker publishes its assigned provider's changes with fast-forward
pushes, retrying concurrent unrelated updates. Same-provider conflicts stop
the worker. An unresolved target fails its sync job. The global risk report
warns on gaps and fails if any file has zero verified readable copies.
With one readable ID, write-only transfers wait for a later sync after the
second ID verifies. Each matrix is limited to 256 jobs. The summary omits filenames and signed download URLs. A degraded result can
persist while a copy waits for its next check. HTTP 404 immediately marks the link missing. Scheduled sync rechecks an initial HTTP 410. Network or browser failures reset the confirmation count.
If all readable sources are confirmed missing, sync rechecks the remaining
listings. Actions persists the result before failing with an error and
clickable public page links in the job summary. Unknown listings are
excluded. If a manual download succeeds, check its SHA-256 and re-add it.
A new local seed after total loss starts a fresh 72-hour cycle. This alert
also applies before the third link exists if both initial copies disappear.

A stale batch cannot overwrite a newer record. Rerun sync after a merge conflict.

---

## 5. Use case 2 — files that already live on a host

Migrating from Buzzheavier-Keeper or any existing links? **No local upload
needed** — FileEver adopts the existing copy and the robot fills the rest.

Single file:

```bash
python -m fileever --data-dir ../fileever-data adopt --host buzzheavier \
    --id 7xfbvc5tkwnc --repair
```

A whole link list (`links.txt`, one URL per line, `#` comments allowed):

```text
# links.txt
https://buzzheavier.com/7xfbvc5tkwnc
https://bzzhr.to/abcdefghijk
https://zerofs.link/f/DBWgfHn/
```

```bash
python -m fileever --data-dir ../fileever-data adopt-links --file links.txt --limit 20
```

What adoption does: mints the page once to learn name/size, records a
`sample_hash` from the first/last 64 KiB (without downloading the file), then
`--repair` fills the other hosts from it. Skip `--repair` and let the robot do
it during sync — same result, zero local work.

---

## 6. Use case 3 — everyday operations

```bash
# what do I have and how healthy is it
python -m fileever --data-dir ../fileever-data status

# JSON for scripts
python -m fileever --data-dir ../fileever-data status --json

# manually check copies that are due (default schedule: daily)
python -m fileever --data-dir ../fileever-data check --due --limit 20

# readable checks and listing-only checks on write-only hosts
python -m fileever --data-dir ../fileever-data keepalive --due --limit 20

# debug a single direct link without downloading any bytes
python -m fileever --data-dir ../fileever-data mint buzzheavier <file-id>
```

`status` output:

```
KEY                  SIZE   OK  COPIES
f_88bcf391e2234301   1.0 KB 1/3 buzzheavier:unknown, zerofs:ok, vikingfile:unknown

1 files; manifest: ../fileever-data/manifest.json
```

---

## 7. Use case 4 — a copy disappeared

Sync fills unassigned slots and replaces confirmed losses. To run locally:

```bash
python -m fileever --data-dir ../fileever-data repair --limit 5
python -m fileever --data-dir ../fileever-data repair --key f_88bcf391e2234301
```

Safety rules the robot obeys (and you should too):

- Treat one HTTP 404 or two consecutive HTTP 410 responses as deletion. A challenge
  leaves the existing ID in place for a later check.
- Read sources and readable destinations must pass size and sample checks.
  A write-only destination is checked for listing presence only.

Healthy links are checked without periodic re-uploads. Write-only
hosts receive presence checks only. A listing check might not extend
retention. Confirmed losses trigger uploads from readable copies.

---

## 8. Public ledger

Uploads use the supplied filename. A public ledger exposes filenames,
sizes, file IDs, page links and checksums. Anyone with a link may be able
to download the contents. Only upload files suitable for public sharing.

Old aliases cannot be reversed. Legacy keyed samples cannot be verified:
re-add the original file to create a fresh record. Old encrypted upload
sessions are ignored. SHA-256 integrity checks remain enabled.

## 9. Large files in depth

- **Chunking**: files transfer as `part_size_mb` (default 64 MiB) parts, read
  via HTTP Range from the source and streamed into the target's upload API.
  No whole-file download, ever.
- **Local upload** sends the file once to one readable provider.
- **Actions time**: each file gets independent jobs for its due hosts.
  Verification-only jobs never upload. Each job
  owns only the assigned host's slots. Completed uploads survive a sibling
  job failure. The batch stops starting new parts after 315 minutes, with a
  hard timeout at 325 minutes. Fresh runners can restore encrypted checkpoints when configured.
  At 64 GiB, allow more than 3.47 MiB/s of end-to-end throughput per copy.
- **Memory**: big VikingFile parts (1 GB) automatically switch to a single
  worker to stay within runner memory.
- **Tuning**: CI requests four workers, capped at 512 MiB of concurrent part
  payloads or one larger part. Buffer copies and browser memory are extra.
  Large source reads use independently retried ranges. A failed transfer can
  renew its source URL and retry up to twice within the job budget.
  Check the batch log for part counters and the health report for the
  failing stage. Temporary failures are eligible for retry after four hours.
  Manual dispatch with `retry_failed` bypasses that delay only for failed
  uploads without a file ID or pending replacement. Verification-only runs
  never upload. Scheduled ZeroFS uploads use e3 (US East) by default.
  The scheduler permits one ZeroFS upload candidate per run. Two files with
  multipart session losses within 24 hours pause uploads, including manual
  retries. Listing checks continue during this window. A later sync can
  try one file again. Automatic whole-file region restarts are disabled.
  A transient part PUT 404 can be retried twice within the same session.
  A published file returning 404 is still marked missing immediately.
  VikingFile retries completion twice on HTTP 500/502/503/504 using the
  same upload ID and ETags. Persistent errors still fail the health check.

---

## 10. GitHub Actions

`FileEver sync` (schedule + manual):

1. **plan** — pick due files, split into batches (`batch_size`, default 20);
2. **run** — one matrix job per batch, browser under `xvfb-run`, writes
   per-record changes as artifacts;
3. **commit** — merge changes into the `data` branch (`fileever-bot`).

Manual run: **Actions → FileEver sync → Run workflow** with optional `limit`
and `host` inputs. `FileEver adopt` is dispatch-only (single id or multiline
links).

Minutes: free and unlimited on public repositories. Private repositories draw
from the 2000 min/month allowance.

---

## 11. Command reference

```
fileever [--config PATH] [--data-dir DIR] <command> ...
```

| Command | Purpose | Notable flags |
|---|---|---|
| `init` | create config + data dir + manifest | |
| `add PATH` | hash, record, upload one seed | `--host buzzheavier`, `--name`, `--notes`, `--no-verify`, `--json` |
| `adopt --host H --id ID` | register an existing host copy | `--name`, `--size`, `--repair`, `--json` |
| `adopt-links --file F` | adopt many links from a text file | `--host` (for bare ids), `--repair`, `--limit` |
| `check` | verify copies are readable | `--key`, `--host`, `--due`, `--limit` |
| `keepalive` | alias for check, no guaranteed retention extension | same |
| `repair` | fill missing links | `--key`, `--hosts`, `--limit` |
| `sync` | checks + repairs for due files | `--key`, `--batch-file`, `--host`, `--limit` |
| `status` | ledger overview | `--json` |
| `plan` | build due batches (CI internal) | `--host`, `--limit`, `--batch-size`, `--batches-dir` |
| `merge` | merge change records (CI internal) | `--changes-dir` |
| `mint HOST ID` | debug: print a direct link | |

`--json` on most commands emits machine-readable output. By default `add` succeeds once a readable seed is verified. With `--no-verify`,
an uploaded ID suffices. Use `status --health` to check all required slots.

---

## 12. Configuration reference

```yaml
data_dir: ./data            # ledger location (or FILEEVER_DATA_DIR env)
replica_policy:
  buzzheavier: read_write
  zerofs: write_only
  vikingfile: write_only
batch_size: 20              # Actions matrix batch size
part_size_mb: 64            # upload chunk size
timeout: 60                 # HTTP timeout (s)
upload_workers: 2           # parallel part uploads per host
check_interval_days: 1      # readability re-check cadence
browser:
  headless: false           # keep false; CI uses xvfb-run
  channel: chrome           # chrome | msedge (falls back automatically)
  profile_dir: .browser-profile
  timeout_seconds: 90
hosts:
  buzzheavier: {enabled: true, account_id: ""}
  zerofs: {enabled: true, bucket_code: "e3"}
  vikingfile: {enabled: true, user: ""}
```

Environment overrides: `FILEEVER_DATA_DIR`, `FILEEVER_CONFIG`,
`BUZZHEAVIER_ACCOUNT_ID`, `ZEROOFS_BUCKET_CODE`, `VIKINGFILE_USER`,
`FILEEVER_PROXY`.

---

## 13. Troubleshooting

| Symptom | Meaning | Fix |
|---|---|---|
| `status: unknown` everywhere | Cloudflare blocked the browser | usually clears next run; check `mint HOST ID` |
| `VikingFile Turnstile did not produce a download link` | VikingFile's widget refuses to issue tokens on many IPs (invisible mode — nothing to click) | set `CAPSOLVER_API_KEY` or `TWOCAPTCHA_API_KEY` (opt-in paid solver, ~$1/1000 solves); the token is injected via the page's own callback |
| `Buzzheavier challenge during token step (HTTP 403)` | CF is hostile to your IP | retry later, set `FILEEVER_PROXY` (now also applied to the browser), or a solver key |
| `patchright/playwright is not installed` | missing dep | `pip install patchright` |
| `No usable Chrome/Edge channel` | no system browser | install Chrome or Edge |
| upload restarts from 0 | host expired the session | expected; the cursor was discarded safely |
| `size mismatch` → `unknown` | host copy differs from ledger | inspect; never force-repair over it |
| CI browser hangs | headless managed challenge | keep `headless: false` + `xvfb-run` (workflow does) |

Nothing here loses data: statuses are conservative by design, and a repair
only ever reads from a verified-healthy peer.

---

## 14. For AI agents

This repository ships a universal agent skill in `.agents/skills/fileever/`
(the cross-tool Agent Skills location) with a mirror at
`.claude/skills/fileever/`. It teaches coding agents how to operate FileEver
safely — the invariants, the command cookbook, and the failure semantics.
Open the repository (or your instance of it) with any Agent Skills-compatible
agent (OpenCode reads `.agents/skills` natively, Claude Code reads the
`.claude` mirror) and ask for "fileever" tasks; the agent loads the skill
automatically. For other tools, copy the folder into that tool's skills
directory or point its skill configuration at it.

### Verify without uploading

Use the FileEver sync workflow's `verify_only` checkbox, or run
`python -m fileever sync --verify-only --json`. This forces a keepalive
and sample check on existing unconfirmed and healthy IDs, including those
not due yet. It updates the ledger and skips uploads.
The normal schedule still uses the configured check interval (one day
by default). When no source is readable, blocked copies are scheduled for
another check within six hours, subject to runner availability.

VikingFile metadata alone cannot restore a file. The browser checks for a
verification token before waiting for the download link. On a local interactive run, complete
any required verification in the browser. A blocked download with matching
metadata appears in `present_but_blocked` and remains outside quorum.

To retire a test record without deleting it, list its exact key on a line
in `.fileever-ignore` at the repository root. Scheduled plans, automatic
sync selection and health reporting skip those keys. Normal status still
lists them. Explicit keys and batch files override this filter.

### Rechecking an uploaded file

Actions stores a new ID before verification and publishes the verified
result separately. The worker rechecks unknown IDs on its own provider in
up to two fresh browser sessions per phase. To check unknown IDs locally,
run `python -m fileever recheck --host buzzheavier`. This never uploads.
