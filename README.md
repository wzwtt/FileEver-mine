# FileEver

Multi-host file copies with browser-assisted direct-link minting.

## 快速开始 · 上传一个文件

使用 PowerShell 7、Python 3.11+、Chrome 或 Edge，以及支持 SHA-256 仓库的 Git。提交账本需要配置好 GPG 签名。

### 1. 首次准备

如果已经在本机的 `FileEver` 代码目录，且 `.venv` 已安装依赖，直接从下面的**克隆个人账本**开始。新电脑先执行以下命令。

```powershell
git clone https://github.com/wzwtt/FileEver-mine.git FileEver-local
Set-Location FileEver-local
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
```

**克隆个人账本**，仅需一次。下面明确指定自用仓库，即使本地代码来自模板，也会将账本推到自用仓库。已有 `../fileever-data` 时，先核对它的远端地址和分支。

```powershell
git clone --single-branch --branch data https://github.com/wzwtt/FileEver-mine.git ../fileever-data
git -C ../fileever-data remote get-url origin
git -C ../fileever-data branch --show-current
```

确认输出为 `wzwtt/FileEver-mine` 的地址和 `data` 分支。原始文件请放在账本目录之外。

### 2. 上传文件

每次新开 PowerShell，先在代码目录执行下面一行，输入与 Actions Secret 同名且**值相同**的原密钥。请勿把密钥写入仓库或命令历史。

```powershell
$env:FILEEVER_NAME_KEY = Read-Host "FILEEVER_NAME_KEY" -MaskInput
```

将下面的路径换成你要上传的文件。文件名匿名化不保护文件内容，敏感文件请先自行加密。

```powershell
$file = 'D:\Backups\example.zip'
git -C ../fileever-data pull --ff-only && .\.venv\Scripts\python.exe -m fileever --data-dir ../fileever-data add "$file"
.\.venv\Scripts\python.exe -m fileever --data-dir ../fileever-data status
```

程序默认向 Buzzheavier 上传两份。验证期间请保留浏览器窗口。检查上传结果中的两个 ID 是否不同，以及新记录是否显示 `buzzheavier:ok` 和 `buzzheavier#2:ok`。中断后可用相同文件和密钥重跑上传命令。若已有未提交的本地进度，请先检查账本目录，避免覆盖本地修改。

### 3. 推送账本，交给 Actions 补齐副本

先检查改动，再提交账本。上传原文件由 FileEver 完成，Git 只提交 JSON 记录和清单。

```powershell
git -C ../fileever-data status --short
git -C ../fileever-data add -- files manifest.json && git -C ../fileever-data commit -S -m "Record FileEver upload" && git -C ../fileever-data push origin HEAD:data
```

打开 [FileEver sync](https://github.com/wzwtt/FileEver-mine/actions/workflows/fileever.yml)，点击 **Run workflow**，选择 `main`，平台留空，不勾选 `verify_only`。也可以等待每六小时一次的定时任务。Actions 会从可读链接向 ZeroFS 和 VikingFile 各复制一份。

任务结束后拉取最新账本，核对刚上传的记录。

```powershell
git -C ../fileever-data pull --ff-only && .\.venv\Scripts\python.exe -m fileever --data-dir ../fileever-data status
```

完整记录应显示 **2/2** 个可读链接，同时有 `zerofs:present` 和 `vikingfile:present`。后两者只确认文件存在。以后上传其他文件，重复第 2、3 步即可。省略 `--data-dir` 会默认写入本地 `./data`，线上任务看不到这些记录。

## Overview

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

## More commands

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
- with the default `upload_anon_names: auto`, a configured key also
  pseudonymizes filenames on the upload hosts.

Leave the variable unset to store plain names (the previous behaviour).

## GitHub Actions

Only for a fresh, clean clone with no existing `data` branch, create the ledger once:

```bash
git switch --orphan data
git commit -S --allow-empty -m "Initialize FileEver ledger"
git push -u origin data
git switch main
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
