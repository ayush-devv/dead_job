"""Shared wiring for the core command-line groups: data directory, mode, config, database.

``SNOOZEHIRE_DATABASE_URL`` overrides the database (one shared database on the team
server); otherwise laptop mode uses ``storage.database_url`` from the member's config
or SQLite in the data directory.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

from snoozehire.contracts.config import RunMode, SnoozeHireConfig

from .paths import DATABASE_FILE, default_data_dir, kek_path
from .provider import FileConfigProvider

__all__ = ["DATABASE_URL_ENV", "Runtime"]

DATABASE_URL_ENV = "SNOOZEHIRE_DATABASE_URL"


@dataclass(slots=True)
class Runtime:
    """Where things are for one CLI invocation."""

    data_dir: Path = field(default_factory=default_data_dir)
    mode: RunMode = RunMode.LAPTOP
    configs: FileConfigProvider = field(init=False)

    @classmethod
    def create(cls, data_dir: Path | None, mode: RunMode = RunMode.LAPTOP) -> Runtime:
        """A runtime for ``data_dir`` (None: the default data directory)."""
        return cls(data_dir=data_dir or default_data_dir(), mode=mode)

    def __post_init__(self) -> None:
        self.data_dir = self.data_dir.expanduser()
        self.configs = FileConfigProvider(self.data_dir, mode=self.mode)

    def config(self, member_id: str) -> SnoozeHireConfig:
        """The member's validated config (raises ConfigError)."""
        return self.configs.get(member_id)

    def database_url(self, member_id: str | None = None) -> str:
        """The database URL for this installation."""
        override = os.environ.get(DATABASE_URL_ENV)
        if override:
            return override
        if self.mode is RunMode.LAPTOP and member_id is not None:
            configured = self.config(member_id).storage.database_url
            if configured:
                return configured
        path = (self.data_dir / DATABASE_FILE).resolve()
        return f"sqlite+aiosqlite:///{path.as_posix()}"

    @property
    def kek_file(self) -> Path:
        """The key-encryption key file (server mode)."""
        return kek_path(self.data_dir)
