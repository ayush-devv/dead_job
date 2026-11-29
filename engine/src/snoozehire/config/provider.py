"""Config providers: each run gets its member's validated config (G1, G2, TM2).

:class:`FileConfigProvider` re-reads a member's YAML file whenever it changes on disk,
so edits apply on the next run without a restart or any prompt editing (G2).
"""

from __future__ import annotations

import os
import tempfile
import threading
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path

from snoozehire.contracts.config import RunMode, SnoozeHireConfig
from snoozehire.contracts.errors import ConfigError

from .loader import dump_config, load_config
from .paths import config_path

__all__ = ["FileConfigProvider", "StaticConfigProvider"]


@dataclass(frozen=True, slots=True)
class _Cached:
    mtime_ns: int
    size: int
    config: SnoozeHireConfig


class FileConfigProvider:
    """A :class:`~snoozehire.contracts.config.ConfigProvider` over YAML files.

    In laptop mode a missing file means the defaults (first run before setup); in
    server mode an unknown member is an error, so nothing runs for them by accident.
    """

    def __init__(self, data_dir: Path, *, mode: RunMode = RunMode.LAPTOP) -> None:
        self._data_dir = data_dir
        self._mode = mode
        self._cache: dict[str, _Cached] = {}
        self._lock = threading.Lock()

    @property
    def mode(self) -> RunMode:
        """Laptop or server layout."""
        return self._mode

    def path_for(self, member_id: str) -> Path:
        """The member's config file."""
        return config_path(self._data_dir, member_id, self._mode)

    def get(self, member_id: str) -> SnoozeHireConfig:
        """Return the member's config or raise :class:`ConfigError` (G2)."""
        path = self.path_for(member_id)
        try:
            stat = path.stat()
        except FileNotFoundError:
            if self._mode is RunMode.LAPTOP:
                return SnoozeHireConfig(member_id=member_id)
            msg = f"no config for member {member_id!r} (expected {path})"
            raise ConfigError(msg, [msg]) from None
        with self._lock:
            cached = self._cache.get(member_id)
            if cached and (cached.mtime_ns, cached.size) == (stat.st_mtime_ns, stat.st_size):
                return cached.config
        config = load_config(path, member_id=member_id)
        with self._lock:
            self._cache[member_id] = _Cached(stat.st_mtime_ns, stat.st_size, config)
        return config

    def save(self, config: SnoozeHireConfig) -> Path:
        """Write ``config`` atomically (temp file + rename) and return its path."""
        path = self.path_for(config.member_id)
        path.parent.mkdir(parents=True, exist_ok=True)
        text = dump_config(config)
        fd, tmp = tempfile.mkstemp(prefix=".config-", suffix=".yaml", dir=path.parent)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(text)
            Path(tmp).replace(path)
        except BaseException:
            Path(tmp).unlink(missing_ok=True)
            raise
        with self._lock:
            self._cache.pop(config.member_id, None)
        return path


class StaticConfigProvider:
    """A fixed set of configs (tests, embedding, the integrator's wiring)."""

    def __init__(self, configs: Iterable[SnoozeHireConfig] = ()) -> None:
        self._configs = {c.member_id: c for c in configs}

    def set(self, config: SnoozeHireConfig) -> None:
        """Add or replace a member's config."""
        self._configs[config.member_id] = config

    def get(self, member_id: str) -> SnoozeHireConfig:
        """Return the member's config or raise :class:`ConfigError`."""
        try:
            return self._configs[member_id]
        except KeyError:
            msg = f"no config for member {member_id!r}"
            raise ConfigError(msg, [msg]) from None
