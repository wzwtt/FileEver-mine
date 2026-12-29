from __future__ import annotations

import copy
import os
from pathlib import Path
from typing import Any

import yaml

DEFAULT_POLICY = {"buzzheavier": "read_write", "zerofs": "write_only", "vikingfile": "write_only"}

DEFAULTS: dict[str, Any] = {
    "data_dir": "./data",
    "batch_size": 20,
    "part_size_mb": 64,
    "timeout": 60,
    "upload_workers": 2,
    "check_interval_days": 1,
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
        return max(1, int(os.getenv("FILEEVER_TRANSFER_WORKERS") or self.raw.get("upload_workers") or 2))

    def transfer_workers(self, part_size):
        # Keep in-flight payloads bounded even with server-selected part sizes.
        return min(self.upload_workers, max(1, (512 * 1024**2) // part_size))

    @property
    def check_interval_days(self) -> int:
        return int(self.raw.get("check_interval_days") or 1)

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
            raise ValueError("replica_policy: legacy was removed. Set read_write or write_only per host.")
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
