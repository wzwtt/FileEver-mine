# AGENTS.md

Guidance for AI coding agents working in this repository. Written 2026-12-13;
reflects the state after the MVP push (`main` @ `fec701a`, `data` @ `9e983f1`).

## What this project is

Local add uploads one readable seed. Actions fills the remaining slots.
By default Buzzheavier has two verified IDs initially and a third 72 hours
after both are verified. Repair confirmed losses immediately once a slot
exists. If all readable links are lost, fail the Actions health check and
report confirmed listing URLs for manual transfer. ZeroFS and VikingFile
each have one listing. Only verified readable copies can supply repairs.
There is no cold store or paid dependency. Alert if no source remains.

Core mechanism: a real browser (Patchright driving system Chrome/Edge, headful
under `xvfb-run` on CI) clears Cloudflare/Turnstile and **mints a signed direct
URL**. File bytes are never downloaded through the browser; transfers are
chunked `HTTP Range` reads piped into each host's upload API.

Adapted from [Buzzheavier-Keeper](https://github.com/wzwtt/Buzzheavier-Keeper)
(MIT) — the two-tier curl_cffi + Patchright pattern and the Cloudflare/Turnstile
handling details.

## Layout map

| Path | Role |
|---|---|
| `fileever/browser.py` | `BrowserMinter` (patchright), per-host `mint_*`, curl_cffi fast path for Buzzheavier |
| `fileever/hosts/*.py` | Upload adapters (public APIs, anonymous or bearer account id); each accepts a resume `cursor` and reports per-part progress |
| `fileever/http.py` | `probe_range` (GET+Range, **not HEAD** — HEAD is 403 on some S3-backed links), part reads, sample hash |
| `fileever/service.py` | `add` / `adopt` / `check` / `keepalive` / `repair` / `sync` orchestration; `add` uploads one readable seed and CI replicates; persists `part_cursor` between parts |
| `fileever/ledger.py` | Per-file JSON records under `data/files/<2-hex>/<key>.json` + `manifest.json` |
| `fileever/queue.py` | Due-queue selection, batch planning |
| `fileever/cli.py` | All commands; `--json` for CI consumption |
| `.github/workflows/fileever.yml` | schedule/dispatch: fileever/ci.py schedules isolated file/provider workers with incremental publication and global risk reporting |
| `.github/workflows/fileever-adopt.yml` | dispatch-only: adopt a single id or multiline links into the ledger |

## Hard invariants — do not break these

1. One explicit HTTP 404 or two consecutive 410 responses mark a link missing.
   Challenges, 403, 429, 5xx and browser failures are unknown. Repair missing
   slots from a verified readable copy, including absent write-only listings.
2. **The browser never downloads file bytes.** It mints a link and hands back
   URL + cookies + UA. Bytes flow through `httpx` Range requests. This is what
   makes 100 GB files possible on a 14 GB runner.
3. **Sample-hash verification on repair.** `sample_hash` is
   `sha256(first 64 KiB || last 64 KiB)`. Repair verifies the source before
   upload and readable targets after upload; a mismatch marks `repair_failed` instead
   of propagating corruption.
4. **Readability probe uses GET+Range (`probe_range`), not HEAD.** HEAD returns
   403 on VikingFile's S3 redirect even when GET works (this was a real bug).
5. **`read_range` streams.** Never call `.text`/`.content` on a streamed
   response before checking status — a 200 full-body answer would buffer the
   whole file into memory.
6. **ZeroFS / VikingFile need one browser page per file download token.**
   `cf_clearance` cookies help, but the Turnstile token is page-scoped. Browser
   minting, not bandwidth, is the throughput bottleneck for many small files.
7. **The `data` branch is public.** It exposes filenames and host ids. Do not
   add secrets there. Upload checkpoints belong in the local user cache.

## Current limitations (known, accepted for MVP)

- **Resume is best effort.** Large Actions jobs can restore sealed checkpoints with FILEEVER_RESUME_KEY while provider sessions remain valid.
- Listing checks cannot establish download access or guarantee retention.
- Healthy links are never re-uploaded on a timer.
- Selectors in `browser.py` are the fragile part; a host redesign only touches
  that adapter.

## Repo conventions

- **GPG-signed commits are required.** Use `git commit -S` (signing subkey
  `FB6E61CF…`, master `6BD3C7ACE0A174C7`). CI/docs assume signed history.
- **The GitHub repository uses the SHA-256 object format** (user chose it at
  repo creation). If you recreate `.git`, init with
  `git init -b main --object-format=sha256`; pushing a SHA-1 repo to this remote
  fails with *"the receiving end does not support this repository's hash
  algorithm"*.
- Two branches: `main` (code) and `data` (orphan, ledger only). Local ledger
  lives in `data/` which is gitignored on `main`; CI checks out the `data`
  branch into a worktree at `../fileever-data`.
- `afu-rawdump-ui.png` in the working directory is an **unrelated user file**
  from another project — it is gitignored and must not be committed.
- Docs default to English; user-facing chat is Chinese.

## Commands

```bash
# setup
python -m pip install -r requirements.txt   # httpx, PyYAML, curl_cffi, patchright
cp config.example.yml config.yml
python -m fileever init

# tests (no network, stdlib unittest)
python -m compileall -q fileever tests
python -m unittest discover -s tests -v

# add a new local file: one seed copy locally, CI fills the rest
python -m fileever add ./file.bin                  # seed -> first enabled host
python -m fileever add ./file.bin --host buzzheavier

# adopt existing host copies without downloading (sample hash from ranges)
python -m fileever adopt --host buzzheavier --id <id> --repair
python -m fileever adopt-links --file links.txt --host buzzheavier --limit 20

# operations
python -m fileever check --due --limit 20
python -m fileever keepalive --due --limit 20
python -m fileever repair --limit 5
python -m fileever sync --limit 20          # due checks + repairs
python -m fileever status

# debug a direct link (no file bytes downloaded)
python -m fileever mint buzzheavier <id>
```

On Linux CI run browser commands under
`xvfb-run -a -s "-screen 0 1280x1024x24"` (managed challenges do not reliably
auto-solve headless; verified by Buzzheavier-Keeper and us).

Optional env: `BUZZHEAVIER_ACCOUNT_ID`, `VIKINGFILE_USER`,
`ZEROOFS_BUCKET_CODE`, `FILEEVER_PROXY`, `FILEEVER_DATA_DIR`, `FILEEVER_CONFIG`.

## Observed smoke-test results (2026-12-12, local Windows Chrome)

- 1 KB probe uploaded to all three hosts via the code paths (anonymous).
- Direct-link mint: Buzzheavier ≈ 6 s (fast path currently loses to CF on this
  IP and falls back to browser), ZeroFS ≈ 23 s, VikingFile ≈ 21 s.
- `check` = `ok` on all three; VikingFile needed the GET-range probe fix above.
- `adopt --repair` from Buzzheavier → ZeroFS + VikingFile passed, sample hashes
  matched. Probe files stay public until free-tier expiry; no user data used.

## Observed smoke-test results (2026-12-14, local Windows Edge, no Chrome installed)

- 1 KB probe `add` uploaded to all three hosts; ZeroFS verified `ok` end to end.
- Buzzheavier mint: page cleared but the token-step AJAX got 403 (CF on this IP);
  VikingFile Turnstile never produced `#download-link` in 75 s (plain httpx sees
  the element + widget, so selectors still match the page — the widget just
  didn't solve). Both stayed `unknown` with retry tomorrow, and `repair` was
  correctly NOT triggered — invariant 1 held under real conditions.
- 70 unit tests green (adapters + resume + http + service + anon + cli + util).
