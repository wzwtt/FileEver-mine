# FileEver

Multi-host file copies with browser-assisted direct-link minting.

## 图形上传工具

Windows 双击 **FileEver.cmd**，macOS 双击 **FileEver.command**，Linux 将 **FileEver.command** 作为可执行脚本打开。首次使用请准备带 Tk 的 Python 3.11+、支持 SHA-256 仓库的 Git、Chrome 或 Edge，并配置 Git 登录和 GPG 签名。启动器可创建虚拟环境并安装依赖。

1. 将仓库设为 `wzwtt/FileEver-mine`。程序会在本机记住此设置。
2. 点击 **选择文件**，可多选。点击 **上传并推送**，确认目标并保留浏览器窗口。按提示完成 GPG 签名。程序只提交验证通过的记录和清单。
3. 等待定时同步，或点击 **打开 Actions**，按默认设置运行 **FileEver sync**。在 **云端账本 → 刷新账本** 查看结果，双击记录可复制链接。

请保留原件直到副本补齐。签名或推送失败时，重新选择相同文件即可重试。进度保存在 Windows 的 `%LOCALAPPDATA%/FileEver` 或其他平台的 `~/.local/share/FileEver`。程序在临时目录操作账本，不会强制推送。公开账本会显示文件名、校验值和链接，请仅上传可公开的内容。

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

将下面的路径换成你的文件。上传使用原文件名，公开账本会显示文件名、校验值和网盘链接，请只上传可以公开分享的内容。

```powershell
$file = 'D:\Backups\example.zip'
git -C ../fileever-data pull --ff-only && .\.venv\Scripts\python.exe -m fileever --data-dir ../fileever-data add "$file"
.\.venv\Scripts\python.exe -m fileever --data-dir ../fileever-data status
```

本机只向 Buzzheavier 上传一份。验证期间请保留浏览器窗口。看到一个 ID、`buzzheavier:ok` 和 **1/2** 就可以推送账本。中断后请用同一台电脑、同一份文件和同一个账本重跑上传命令。请保留原文件，直到云端补齐副本。

### 3. 推送账本，交给 Actions 补齐副本

先检查改动，再提交账本。上传原文件由 FileEver 完成，Git 只提交 JSON 记录和清单。

```powershell
git -C ../fileever-data status --short
git -C ../fileever-data add -- files manifest.json && git -C ../fileever-data commit -S -m "Record FileEver upload" && git -C ../fileever-data push origin HEAD:data
```

打开 [FileEver sync](https://github.com/wzwtt/FileEver-mine/actions/workflows/fileever.yml)，点击 **Run workflow**，选择 `main`，平台留空，不勾选 `verify_only`。也可以等待每六小时一次的定时任务。Actions 会先补齐 Buzzheavier 的第二个链接，再向 ZeroFS 和 VikingFile 各上传一份。

任务结束后拉取最新账本，核对刚上传的记录。

```powershell
git -C ../fileever-data pull --ff-only && .\.venv\Scripts\python.exe -m fileever --data-dir ../fileever-data status
```

前两份通过验证后，**2/2** 个可读链接加上 `zerofs:present` 和 `vikingfile:present` 即为正常。后两者只确认文件存在。满 72 小时后的首次同步会补齐第三份，届时应显示 **3/3**。如果可读副本全部确认丢失，请查看 Actions 错误和任务摘要中的人工转存链接，手动下载、核对 SHA-256 后重新上传。

以后上传其他文件，重复第 2、3 步即可。省略 `--data-dir` 会默认写入本地 `./data`，线上任务看不到这些记录。

## Overview

FileEver builds up to three readable Buzzheavier links and one listing each on
ZeroFS and VikingFile. Configure `replica_policy` in `config.yml` to change
platform roles. The gitignored config only applies locally. Use the same
roles on the runner when customizing the defaults. A readable sibling is the preferred repair source. Only
verified readable links can supply bytes for automatic recovery. Presence
checks do not guarantee retention or download access.

This is a working MVP intended for a public GitHub repository and free Actions
minutes. It deliberately does not include captcha solving or token forgery: the
browser performs the same verification a human would, and the file bytes never go
through the browser.

**Documentation**: the full example-driven manual lives in
[docs/USAGE.md](docs/USAGE.md) — setup walkthroughs, large-file guidance,
public ledger visibility, and a complete command/configuration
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

Local `add` uploads one seed to a readable host. After you push the ledger,
Actions fills every due slot. Healthy links keep their IDs.
The default daily patrol checks each link separately. One HTTP 404 or two
consecutive HTTP 410 responses confirm loss. Challenges and transient failures defer the check.

Select a single readable seed host if needed.

```bash
python -m fileever add ./some-file.bin --host buzzheavier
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

Process due checks and repairs.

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

Each readable host has its own 72-hour timer. It starts when two distinct
links pass verification. Routine checks and repairs do not reset it. Once
the third link exists, sync restores any missing links immediately from a
verified survivor. Links on one provider still share outage risk.

If all readable links are confirmed gone, Actions saves the ledger, fails
the health check and lists the remaining confirmed file pages in its error
and job summary. Download the original manually from a surviving host,
verify its SHA-256 against the ledger, then upload it through the desktop
app or `add`. This starts a new three-day cycle. A listing alone cannot
guarantee a successful download.

## Public ledger

Uploads use the supplied filename. A public ledger exposes filenames,
sizes, file IDs, page links and checksums. Anyone with a link may be able
to download the contents. Only upload files suitable for public sharing.

Old aliases cannot be reversed. Legacy keyed samples cannot be verified:
re-add the original file to create a fresh record. Old encrypted upload
sessions are ignored. SHA-256 integrity checks remain enabled.

## GitHub Actions

Only for a fresh, clean clone with no existing `data` branch, create the ledger once:

```bash
git switch --orphan data
git commit -S --allow-empty -m "Initialize FileEver ledger"
git push -u origin data
git switch main
```

Each Actions worker owns one file on one provider. It publishes checks,
new IDs and verification results directly to the `data` branch. Other jobs can
continue during a slow upload. One readable seed gets priority over mirrors.
Write-only uploads wait for two readable IDs and a later sync. ZeroFS is
limited to one upload candidate per run. Two distinct files reporting lost
multipart sessions within 24 hours pause uploads while listing checks continue.

The repository report lists every gap. A missing verified source fails the run.
A sync job fails for unresolved slots on its assigned provider. Other files'
gaps remain visible as warnings. Use `python -m fileever status --health`
for strict whole-ledger validation. The workflow uses `xvfb-run`, system Chrome, and
`patchright`, matching the approach proven by
[Buzzheavier-Keeper](https://github.com/wzwtt/Buzzheavier-Keeper).

Secrets (all optional for anonymous uploads):

- `BUZZHEAVIER_ACCOUNT_ID`
- `VIKINGFILE_USER`
- `FILEEVER_PROXY` (only if you already have one; not required by the code)

## Limits and honest caveats

- **No cold backup by design.** If all three hosts delete the file, it is gone.
- **Turnstile is per file page on ZeroFS/VikingFile.** A browser session can be
  reused, but each file's download token is generated on its own page. Browser
  minting, not bandwidth, is the bottleneck for many small files.
- The `keepalive` alias performs the same checks as `check`. Accessing a
  listing does not prove that the provider extended its retention period.
  Upload checkpoints cannot restore an expired provider session.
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
