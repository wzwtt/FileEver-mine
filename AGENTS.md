# AGENTS.md

Guidance for AI coding agents working in this repository. Written 2026-12-13;
reflects the state after the MVP push (`main` @ `fec701a`, `data` @ `9e983f1`).

## What this project is

FileEver keeps **peer copies** of each file on three free file hosts
(Buzzheavier, ZeroFS, VikingFile). Any healthy copy can be used as a source to
rebuild a missing copy on another host. There is **no cold-backup tier and no
paid dependency by explicit user decision**: losing all three copies is accepted
(only alert, never "recover" from a cold store).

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
| `fileever/anon.py` | Filename pseudonymization (`FILEEVER_NAME_KEY` → HMAC `anon:<16 hex>`) applied on ledger/manifest serialization |
| `fileever/service.py` | `add` / `adopt` / `check` / `keepalive` / `repair` / `refresh` / `sync` orchestration; `add` uploads one seed host (`add_hosts`, default 1) and CI replicates; persists `part_cursor` between parts |
| `fileever/ledger.py` | Per-file JSON records under `data/files/<2-hex>/<key>.json` + `manifest.json` |
| `fileever/queue.py` | Due-queue selection, batch planning |
| `fileever/cli.py` | All commands; `--json` for CI consumption |
| `.github/workflows/fileever.yml` | schedule/dispatch: plan → matrix run → commit to `data` branch |
| `.github/workflows/fileever-adopt.yml` | dispatch-only: adopt a single id or multiline links into the ledger |

## Hard invariants — do not break these

1. **A Cloudflare/Turnstile challenge is not a dead file.** Only an explicit
   404/410 (ideally confirmed twice) may set `status=missing`. 403/429/5xx and
   browser failures set `status=unknown`. `repair` is triggered by
   `ok_count < quorum` only.
2. **The browser never downloads file bytes.** It mints a link and hands back
   URL + cookies + UA. Bytes flow through `httpx` Range requests. This is what
   makes 100 GB files possible on a 14 GB runner.
3. **Sample-hash verification on repair.** `sample_hash` is
   `sha256(first 64 KiB || last 64 KiB)`. Repair verifies the source before
   upload and the target after upload; a mismatch marks `repair_failed` instead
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
   add secrets there. When `FILEEVER_NAME_KEY` is set, names are persisted as
   HMAC pseudonyms (`anon:…`, see `fileever/anon.py`) — never re-encrypt a
   pseudonym, and never write the plaintext name to disk.

## Current limitations (known, accepted for MVP)

- **Cross-job resume works, but only from the last persisted part.**
  `copy.part_cursor` is saved after each completed part; a crashed transfer
  resumes from there. If the host expires the session meanwhile (Buzzheavier
  410, expired S3 presigned URLs), the cursor is discarded and the next run
  restarts from byte 0.
- **Pseudonymized names degrade gracefully, not perfectly.** With
  `FILEEVER_NAME_KEY` set, `repair`/`refresh` in later runs can no longer know
  the real filename (it was never stored), so recreated copies are named by
  their pseudonym.
- **Turnstile per-site behaviour (2026-12-14 verified live):** ZeroFS's widget
  issues tokens to a stealth browser (patchright + token-poll + at most one
  checkbox click — hammering the checkbox resets the loop and was the old
  bug). VikingFile's widget refuses to issue tokens entirely on both local
  Edge and CI Chrome (invisible mode, checkbox unreachable, 180 s patience
  tested) — for VikingFile the reliable path is solver-API injection
  (`CAPSOLVER_API_KEY` / `TWOCAPTCHA_API_KEY`, opt-in paid, injects via the
  page's global `cloudflareCallback`). CI retest with the no-hammering code
  is still pending.
- ZeroFS free retention = 15 days inactive, VikingFile = 15 days without
  download; `next_refresh` (default 10 days) triggers a same-host re-upload.
  A 1-byte Range **does** count as activity (verified: ZeroFS page counter went
  0 → 1 after a probe).
- Buzzheavier has no published retention policy; existing Keeper behaviour
  (last-byte ping) is assumed.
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

# add a new local file: one seed copy locally (add_hosts), CI fills the rest
python -m fileever add ./file.bin                  # seed -> first enabled host
python -m fileever add ./file.bin --hosts a,b      # explicit hosts override

# adopt existing host copies without downloading (sample hash from ranges)
python -m fileever adopt --host buzzheavier --id <id> --repair
python -m fileever adopt-links --file links.txt --host buzzheavier --limit 20

# operations
python -m fileever check --due --limit 20
python -m fileever keepalive --due --limit 20
python -m fileever repair --limit 5
python -m fileever sync --limit 20          # due checks + refreshes + repairs
python -m fileever status

# debug a direct link (no file bytes downloaded)
python -m fileever mint buzzheavier <id>
```

On Linux CI run browser commands under
`xvfb-run -a -s "-screen 0 1280x1024x24"` (managed challenges do not reliably
auto-solve headless; verified by Buzzheavier-Keeper and us).

Optional env: `BUZZHEAVIER_ACCOUNT_ID`, `VIKINGFILE_USER`,
`ZEROOFS_BUCKET_CODE`, `FILEEVER_PROXY`, `FILEEVER_DATA_DIR`, `FILEEVER_CONFIG`,
`FILEEVER_NAME_KEY` (set = pseudonymize file names in the ledger).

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
- `FILEEVER_NAME_KEY` verified live: CLI output shows the plaintext name, while
  the on-disk record and manifest contain `anon:<16 hex>` only.
- 70 unit tests green (adapters + resume + http + service + anon + cli + util).
