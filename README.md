# FileEver

Multi-host file copies with browser-assisted direct-link minting.

FileEver keeps two readable Buzzheavier links and one listing each on
ZeroFS and VikingFile. Configure `replica_policy` in `config.yml` to change
platform roles. A readable sibling is the preferred repair source. Only
verified readable links can supply bytes for automatic recovery. Presence
checks do not guarantee retention or download access.

This is a working MVP intended for a public GitHub repository and free Actions
minutes. It deliberately does not include captcha solving or token forgery: the
browser performs the same verification a human would, and the file bytes never go
through the browser.

**Documentation**: the full example-driven manual lives in
[docs/USAGE.md](docs/USAGE.md) — setup walkthroughs, large-file guidance,
privacy hardening for public repos, and a complete command/configuration
reference. AI agents: this repo ships a universal skill at
`.agents/skills/fileever/` (mirrored to `.claude/skills/`), so any
Agent Skills-compatible agent can operate FileEver out of the box.

## Why the browser only mints links

A 100 GB file cannot be downloaded to a GitHub runner with a 14 GB disk. The
browser is used only to:

1. open the file page and clear Cloudflare/Turnstile;
2. read the signed direct URL (or an in-page JSON response);
3. hand cookies/UA plus that URL to an `httpx` Range client.

The transfer itself is chunked: source `Range` → target upload part. No whole-file
download, no whole-file temporary file.

## Install

```bash
python -m pip install -r requirements.txt
```

`patchright` drives the system Chrome/Edge. On Linux CI, run headful under Xvfb:

```bash
xvfb-run -a -s "-screen 0 1280x1024x24" python -m fileever ...
```

## Quick start

```bash
cp config.example.yml config.yml
python -m fileever init
python -m fileever add ./some-file.bin
python -m fileever status
```

By default `add` uploads twice to Buzzheavier. `add_hosts` counts platforms.
After the ledger is pushed, Actions populates ZeroFS and VikingFile once each.
The default daily patrol checks each link separately. One HTTP 404 or two
consecutive HTTP 410 responses confirm loss. Challenges and transient failures defer the check.

Upload to specific hosts yourself:

```bash
python -m fileever add ./some-file.bin --hosts buzzheavier,zerofs
```

Adopt files that already live on a host (the common migration path). This mints
the page once to learn name/size, records a sample hash from the first/last 64 KiB,
then optionally fills the other hosts:

```bash
python -m fileever adopt --host buzzheavier --id <file-id> --repair
```

Or migrate a whole `links.txt` from Buzzheavier-Keeper:

```bash
python -m fileever adopt-links --file links.txt --host buzzheavier --limit 20
```

Check / keep-alive:

```bash
python -m fileever check --due --limit 20
python -m fileever keepalive --due --limit 20
```

Repair missing copies:

```bash
python -m fileever repair --limit 5
```

With `FILEEVER_NAME_KEY` set, transfers record encrypted per-part progress in the
ledger (`part_cursor`). If a job dies mid-upload (6-hour Actions limit, network
drop), the next run skips the parts the host already accepted and continues. If
the host expired the upload session in the meantime, the stale cursor is
discarded and the transfer restarts cleanly. All three hosts support this
(Buzzheavier PATCH sessions, ZeroFS and VikingFile presigned multipart URLs).

Process due work (checks, refreshes, repairs):

```bash
python -m fileever sync --limit 20
```

Debug a single direct link (no file bytes downloaded):

```bash
python -m fileever mint buzzheavier <file-id>
```

## Ledger layout

```
data/
  files/
    f_/
      f_7c1a9e....json
  manifest.json
  runs/
```

Each file has its own JSON record. A run updates only the records it touched, so
Git diffs stay small even with thousands of files. `manifest.json` is a compact
index for planning.

Copy statuses:

- `ok` — readable, size verified, Range probe succeeded.
- `present` — confirmed listing on a write-only host, excluded from readable sources.
- `unknown` — challenge/network error; retry, never repair on this alone.
- `missing` — one HTTP 404 or two consecutive HTTP 410 responses.
- `repair_failed` — an upload attempt failed; retry next run.
- `superseded` / `lost` — historical or all copies gone.

A complete record has two distinct verified links per readable host and
one confirmed listing per write-only host. A write-only listing cannot
rebuild a file. If both readable links fail, recovery requires another
readable source. Two links on one provider share the same outage risk.

## Filename privacy

The `data` branch is public: its records contain file names. To publish the
ledger without exposing them, set `FILEEVER_NAME_KEY` (any random string, e.g.
a GitHub Actions secret). File names are then stored as deterministic
pseudonyms — `anon:` + the first 16 hex chars of `HMAC-SHA256(key, name)`:

- deterministic: the same name always maps to the same pseudonym, so Git diffs
  stay small and re-saves do not churn;
- irreversible: the plaintext cannot be recovered from the ledger, so keep your
  own `name → pseudonym` note if you need the mapping;
- uploads still use the real file name while it is known in the current run
  (`add`, `adopt`); copies recreated in later runs are named by their pseudonym.

Leave the variable unset to store plain names (the previous behaviour).

## GitHub Actions

The workflow uses a `data` orphan branch as the ledger. Create it once:

```bash
git checkout --orphan data
git rm -rf .
mkdir -p files
git commit --allow-empty -m "init data branch"
git push origin data
git checkout main
```

Then enable the workflow. `plan` selects due files and writes `batches/batch-N.json`;
`run` processes one batch per matrix job; `commit` merges the changed records back
into the `data` branch. The workflow uses `xvfb-run`, system Chrome, and
`patchright`, matching the approach proven by
[Buzzheavier-Keeper](https://github.com/wzwtt/Buzzheavier-Keeper).

Secrets (all optional for anonymous uploads):

- `BUZZHEAVIER_ACCOUNT_ID`
- `VIKINGFILE_USER`
- `FILEEVER_PROXY` (only if you already have one; not required by the code)
- `FILEEVER_NAME_KEY` (optional; set it to pseudonymize file names in the public ledger)

## Limits and honest caveats

- **No cold backup by design.** If all three hosts delete the file, it is gone.
- **Turnstile is per file page on ZeroFS/VikingFile.** A browser session can be
  reused, but each file's download token is generated on its own page. Browser
  minting, not bandwidth, is the bottleneck for many small files.
- **100 GB is a scheduling problem.** A single job has a 6-hour limit. Uploads
  record per-part progress (`part_cursor`) and resume across jobs; if the host
  expires the upload session before the resume, the transfer restarts from
  scratch (the ledger marks the attempt `repair_failed` and retries next run).
- **Host pages change.** The selectors in `browser.py` are the fragile part. If a
  host changes its download button, update that adapter.
- **Public repository metadata.** The ledger stores file names and host ids. If
  the repository is public, the `data` branch is public too. Use opaque names, or
  keep the data branch in a private repository, if filenames are sensitive.
- **Automation may conflict with host terms.** Keep request rates low and respect
  each service's rules.

## Attribution

The two-tier curl_cffi + Patchright approach and several Cloudflare/Turnstile
handling details are adapted from
[Buzzheavier-Keeper](https://github.com/wzwtt/Buzzheavier-Keeper) (MIT).
