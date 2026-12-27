from __future__ import annotations

import copy
import os
from pathlib import Path
from typing import Any

import yaml

DEFAULT_POLICY = {"buzzheavier": "read_write", "zerofs": "write_only", "vikingfile": "write_only"}

DEFAULTS: dict[str, Any] = {
    "data_dir": "./data",
    "quorum": 3,
    "batch_size": 20,
    "part_size_mb": 64,
    "timeout": 60,
    "upload_workers": 2,
    "check_interval_days": 1,
    "refresh_interval_days": 10,
    # Local `add` uploads to this many hosts only; Actions fills the rest.
    "add_hosts": 1,
    # Upload files under pseudonym filenames so host pages show no real name.
    # "auto" = enabled whenever FILEEVER_NAME_KEY is set.
    "upload_anon_names": "auto",
    "browser": {
        "headless": False,
        "channel": "chrome",
        "profile_dir": ".browser-profile",
        "timeout_seconds": 90,
    },
    "hosts": {
        "buzzheavier": {"enabled": True, "account_id": ""},
        "zerofs": {"enabled": True, "bucket_code": "e1"},
        "vikingfile": {"enabled": True, "user": ""},
    },
}


def _deep_merge(base: dict, override: dict) -> dict:
    out = copy.deepcopy(base)
    for key, value in (override or {}).items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = _deep_merge(out[key], value)
        else:
            out[key] = value
    return out


class Config:
    def __init__(self, raw: dict[str, Any], path: Path | None = None):
        self.raw = raw
        self.path = path

    @property
    def data_dir(self) -> Path:
        env = os.environ.get("FILEEVER_DATA_DIR")
        return Path(env or self.raw.get("data_dir") or "./data").expanduser()

    @property
    def quorum(self) -> int:
        return int(self.raw.get("quorum") or 3)

    @property
    def batch_size(self) -> int:
        return int(self.raw.get("batch_size") or 20)

    @property
    def part_size(self) -> int:
        return int(self.raw.get("part_size_mb") or 64) * 1024 * 1024

    @property
    def timeout(self) -> float:
        return float(self.raw.get("timeout") or 60)

    @property
    def upload_workers(self) -> int:
        return max(1, int(self.raw.get("upload_workers") or 2))

    @property
    def check_interval_days(self) -> int:
        return int(self.raw.get("check_interval_days") or 1)

    @property
    def refresh_interval_days(self) -> int:
        return int(self.raw.get("refresh_interval_days") or 10)

    @property
    def add_hosts(self) -> list[str] | int | str:
        """Hosts a local `add` uploads to.

        - int N: the first N enabled hosts (default 1 — upload locally once,
          let the Actions robot replicate to the remaining hosts).
        - list: exactly these host names.
        - "all": every enabled host (the old behaviour).
        The CLI `--hosts` flag overrides this.
        """
        raw = self.raw.get("add_hosts", 1)
        if isinstance(raw, str):
            if raw.strip().lower() in ("all", "*"):
                return "all"
            return [raw.strip()]
        if isinstance(raw, list):
            return [str(h).strip() for h in raw if str(h).strip()]
        try:
            return max(1, int(raw))
        except (TypeError, ValueError):
            return 1

    @property
    def upload_anon_names(self) -> bool:
        """Upload under anon-<digest> filenames so host pages show no real name.

        Defaults to "auto": enabled whenever FILEEVER_NAME_KEY is set — the
        ledger alone cannot hide a filename because host ids construct public
        page URLs; the page itself must be pseudonymous too.
        """
        raw = self.raw.get("upload_anon_names", "auto")
        if isinstance(raw, str) and raw.strip().lower() == "auto":
            from .anon import redaction_key
            return redaction_key() is not None
        return bool(raw)

    @property
    def browser(self) -> dict[str, Any]:
        return self.raw.get("browser") or {}

    def host(self, name: str) -> dict[str, Any]:
        hosts = self.raw.get("hosts") or {}
        cfg = hosts.get(name) or {}
        if name == "buzzheavier":
            cfg = {**cfg, "account_id": os.environ.get("BUZZHEAVIER_ACCOUNT_ID", cfg.get("account_id", ""))}
        elif name == "zerofs":
            cfg = {**cfg, "bucket_code": os.environ.get("ZEROOFS_BUCKET_CODE", cfg.get("bucket_code", "e1"))}
        elif name == "vikingfile":
            cfg = {**cfg, "user": os.environ.get("VIKINGFILE_USER", cfg.get("user", ""))}
        return cfg

    @property
    def policy(self) -> dict[str, str]:
        overrides = self.raw.get("replica_policy", {})
        if overrides == "legacy":
            return {}
        if not isinstance(overrides, dict) or set(overrides) - DEFAULT_POLICY.keys():
            raise ValueError("Invalid replica_policy host")
        modes = {**DEFAULT_POLICY, **overrides}
        policy = {h: modes[h] for h in self.enabled_hosts()}
        if set(policy.values()) - {"read_write", "write_only"} or "read_write" not in policy.values():
            raise ValueError("Choose read_write or write_only and enable at least one readable host")
        return policy

    def enabled_hosts(self) -> list[str]:
        hosts = self.raw.get("hosts") or {}
        return [name for name in ("buzzheavier", "zerofs", "vikingfile") if (hosts.get(name) or {}).get("enabled", True)]

    def proxy(self) -> str | None:
        return os.environ.get("FILEEVER_PROXY") or None


def load_config(path: str | Path | None = None) -> Config:
    config_path = Path(path) if path else Path(os.environ.get("FILEEVER_CONFIG", "config.yml"))
    raw: dict[str, Any] = {}
    if config_path.exists():
        with open(config_path, "r", encoding="utf-8") as f:
            loaded = yaml.safe_load(f) or {}
        if not isinstance(loaded, dict):
            raise ValueError(f"Config must be a mapping: {config_path}")
        raw = loaded
    return Config(_deep_merge(DEFAULTS, raw), config_path if config_path.exists() else None)
