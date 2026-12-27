"""Desktop upload orchestration. Only a disposable data checkout is published."""
from __future__ import annotations

import os
import re
import subprocess
import tempfile
from contextlib import contextmanager
from pathlib import Path

from .config import load_config
from .ledger import Ledger
from .service import FileEverService
from .util import atomic_write_json, read_json, sha256_file

HOME = Path(os.environ.get("LOCALAPPDATA") or Path.home() / ".local" / "share") / "FileEver"
SETTINGS = HOME / "desktop.json"


def repository(value: str) -> str:
    name = value.strip().removeprefix("https://github.com/").rstrip("/").removesuffix(".git")
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9-]*/[a-zA-Z0-9_][a-zA-Z0-9._-]*", name):
        raise ValueError("请输入 GitHub 仓库，例如 用户名/FileEver-mine")
    if name.lower() == "wzwtt/fileever":
        raise ValueError("这是模板仓库。请选择存放文件账本的自用仓库。")
    return name


def git(folder, *args):
    try:
        result = subprocess.run(
            ["git", *args], cwd=folder, stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, encoding="utf-8", errors="replace",
            env={**os.environ, "GIT_TERMINAL_PROMPT": "0"}, timeout=240,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except FileNotFoundError:
        raise RuntimeError("未找到 Git，请安装 Git 并重新启动。") from None
    except subprocess.TimeoutExpired:
        raise RuntimeError("Git 操作超时，请检查网络、登录或签名窗口后重试。") from None
    if result.returncode:
        hints = {"clone": "请检查仓库名、data 分支、Git 版本和登录状态。",
                 "commit": "请检查 Git 用户名、邮箱和 GPG 签名设置，确认口令窗口后重试。",
                 "push": "请检查写权限与网络。若云端已更新，请重新上传以合并最新账本。"}
        raise RuntimeError(f"Git {args[0]} 失败。{hints.get(args[0], '请检查 Git 设置。')}")
    return result.stdout.strip()


@contextmanager
def checkout(repo):
    with tempfile.TemporaryDirectory(prefix="fileever-") as temp:
        path = Path(temp) / "data"
        git(temp, "clone", "--single-branch", "--branch", "data", "--depth=1",
            "--no-tags", "--", f"https://github.com/{repository(repo)}.git", str(path))
        if (path / "manifest.json").is_symlink() or (path / "files").is_symlink() or any(
            p.is_symlink() for p in (path / "files").rglob("*")
        ):
            raise ValueError("账本含有符号链接，已停止写入。")
        yield path


class PendingLedger(Ledger):
    """Keep resumable work across retries without checking it into Git."""

    def __init__(self, folder, remote):
        super().__init__(folder, remote.policy)
        self.remote = remote
        self.ensure()

    def load(self, key):
        # A concurrent cloud update wins over a previously cached upload.
        base = self.root / (key + ".base")
        path = self.remote.path_for(key)
        digest = sha256_file(path) if path.exists() else None
        if base.exists() and read_json(base) == digest:
            cached = super().load(key)
            if cached:
                return cached
        previous = self.remote.load(key)
        self.delete(key)
        atomic_write_json(base, digest)
        return previous

    def forget(self, key):
        self.delete(key)
        (self.root / (key + ".base")).unlink(missing_ok=True)


def history(repo):
    with checkout(repo) as folder:
        records = Ledger(folder, load_config().policy).all()
        return sorted(records, key=lambda r: r.updated_at, reverse=True)


@contextmanager
def upload_lock(home):
    """Protect cached uploads and the shared browser profile across windows."""
    home.mkdir(parents=True, exist_ok=True)
    with (home / "upload.lock").open("a+b") as handle:
        try:
            if os.name == "nt":
                import msvcrt
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise RuntimeError("另一个 FileEver 窗口正在上传，请等待完成后再试。") from None
        yield


def upload(repo, paths, emit, home=HOME):
    """Report per-file results only after a successful, non-forced push."""
    repo = repository(repo)
    config = load_config()
    emit("stage", "正在读取最新账本")
    with upload_lock(home), checkout(repo) as folder:
        remote = Ledger(folder, config.policy)
        pending = PendingLedger(home / "pending" / repo.lower(), remote)
        accepted = {}
        with FileEverService(config, pending, on_progress=lambda *args: emit(*args)) as service:
            for path in paths:
                emit("file", path)
                try:
                    before = path.stat()
                    if not path.is_file() or not before.st_size:
                        raise ValueError("请选择非空的普通文件。")
                    record = service.add_file(path)
                    after = path.stat()
                    if (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns):
                        raise ValueError("上传期间文件发生变化，请重新选择。")
                    if not record.ok_count:
                        raise ValueError("上传或读取验证失败，进度已保留。请检查网络和浏览器后重试。")
                    existing = remote.load(record.key)
                    if existing and existing.ok_count and record.key not in accepted:
                        emit("result", path, "账本已有", existing)
                        pending.forget(record.key)
                        continue
                    if record.key not in accepted:
                        accepted[record.key] = (record, [])
                    accepted[record.key][1].append(path)
                    emit("result", path, "待推送", record)
                except Exception as exc:
                    emit("failed", path, str(exc))
        if not accepted:
            return
        emit("stage", "正在签名，请留意 GPG 口令窗口")
        for record, _ in accepted.values():
            remote.save(record)
        remote.rebuild_manifest()
        files = [remote.path_for(key).relative_to(folder).as_posix() for key in accepted]
        git(folder, "add", "--", "manifest.json", *files)
        git(folder, "commit", "-S", "-m", f"Record {len(files)} verified FileEver seed(s)")
        emit("stage", "正在推送 data 分支")
        git(folder, "push", "origin", "HEAD:data")
        for record, items in accepted.values():
            for path in items:
                emit("result", path, "已推送", record)
            pending.forget(record.key)
