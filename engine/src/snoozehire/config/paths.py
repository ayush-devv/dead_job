"""Where SnoozeHire keeps its files, per OS and per member (ADR-0009, ADR-0011, TM2).

* Laptop mode: ``<data_dir>/config.yaml`` and ``<data_dir>/snoozehire.db``.
* Server mode: ``<data_dir>/members/<member>/config.yaml`` per member, one shared
  database file, and the key-encryption key at ``<data_dir>/keys/kek.key``.

``<data_dir>`` is ``$SNOOZEHIRE_DATA_DIR`` or the per-OS user data directory.
"""

from __future__ import annotations

import os
import re
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import platformdirs
import tzlocal

from snoozehire.contracts.config import RunMode, SnoozeHireConfig

__all__ = [
    "CONFIG_FILE",
    "DATABASE_FILE",
    "DATA_DIR_ENV",
    "KEK_FILE",
    "config_path",
    "data_dir_for",
    "database_url_for",
    "default_data_dir",
    "kek_path",
    "member_dir",
    "member_slug",
    "member_zone",
    "playbooks_dir",
    "sent_log_path",
]

DATA_DIR_ENV = "SNOOZEHIRE_DATA_DIR"
CONFIG_FILE = "config.yaml"
DATABASE_FILE = "snoozehire.db"
KEK_FILE = "kek.key"

_UNSAFE = re.compile(r"[^A-Za-z0-9._@-]")
_WINDOWS_RESERVED = re.compile(r"^(con|prn|aux|nul|com[0-9]|lpt[0-9])(\..*)?$", re.IGNORECASE)


def default_data_dir() -> Path:
    """``$SNOOZEHIRE_DATA_DIR`` or the user data directory (macOS, Windows, Linux)."""
    override = os.environ.get(DATA_DIR_ENV)
    if override:
        return Path(override).expanduser()
    return platformdirs.user_data_path("snoozehire", appauthor=False)


def data_dir_for(config: SnoozeHireConfig) -> Path:
    """The config's ``storage.data_dir`` or :func:`default_data_dir`."""
    return config.storage.data_dir.expanduser() if config.storage.data_dir else default_data_dir()


def member_slug(member_id: str) -> str:
    """A file-name-safe form of a member ID (``:`` is not allowed on Windows)."""
    slug = _UNSAFE.sub(lambda m: f"%{ord(m.group()):02X}", member_id)
    return f"{slug}_" if _WINDOWS_RESERVED.match(slug) else slug


def member_dir(data_dir: Path, member_id: str) -> Path:
    """The member's own directory for evidence, resumes and JDs (TM2, ADR-0009)."""
    return data_dir / "members" / member_slug(member_id)


def playbooks_dir(data_dir: Path, member_id: str) -> Path:
    """The member's accepted playbooks (``<name>/SKILL.md``, X6): proposals the member
    accepted in the console, loaded by later tier-2 runs on that site."""
    return member_dir(data_dir, member_id) / "playbooks"


def sent_log_path(data_dir: Path, member_id: str) -> Path:
    """Where a member's mail connector keeps its sent log (R1; pruned for PV3)."""
    return member_dir(data_dir, member_id) / "mail" / "sent.jsonl"


def config_path(data_dir: Path, member_id: str, mode: RunMode = RunMode.LAPTOP) -> Path:
    """The member's config file in laptop or server layout."""
    if mode is RunMode.LAPTOP:
        return data_dir / CONFIG_FILE
    return member_dir(data_dir, member_id) / CONFIG_FILE


def kek_path(data_dir: Path) -> Path:
    """The key-encryption key file (ADR-0007); keep it out of database backups."""
    return data_dir / "keys" / KEK_FILE


def database_url_for(config: SnoozeHireConfig, data_dir: Path | None = None) -> str:
    """``storage.database_url`` or SQLite in the data directory (ADR-0009)."""
    if config.storage.database_url:
        return config.storage.database_url
    folder = data_dir or data_dir_for(config)
    return f"sqlite+aiosqlite:///{(folder / DATABASE_FILE).resolve().as_posix()}"


def member_zone(config: SnoozeHireConfig) -> ZoneInfo:
    """The member's time zone: ``timezone`` from the config, else the system zone (S1)."""
    if config.timezone:
        return ZoneInfo(config.timezone)
    try:
        return ZoneInfo(tzlocal.get_localzone_name())
    except (ZoneInfoNotFoundError, ValueError):
        return ZoneInfo("UTC")
