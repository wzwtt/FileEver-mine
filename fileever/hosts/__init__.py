from __future__ import annotations

from .base import HostAdapter, HttpSource, LocalSource, Source, UploadResult
from .buzzheavier import BuzzheavierAdapter
from .vikingfile import VikingFileAdapter
from .zerofs import ZeroFSAdapter

ADAPTERS: dict[str, type[HostAdapter]] = {
    "buzzheavier": BuzzheavierAdapter,
    "zerofs": ZeroFSAdapter,
    "vikingfile": VikingFileAdapter,
}


def get_adapter(name: str, config) -> HostAdapter:
    try:
        cls = ADAPTERS[name]
    except KeyError as exc:
        raise ValueError(f"Unknown host: {name}") from exc
    return cls(config)


def all_adapters(config) -> dict[str, HostAdapter]:
    return {name: get_adapter(name, config) for name in config.enabled_hosts()}


__all__ = [
    "ADAPTERS",
    "HostAdapter",
    "HttpSource",
    "LocalSource",
    "Source",
    "UploadResult",
    "all_adapters",
    "get_adapter",
]
