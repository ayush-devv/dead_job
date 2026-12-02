"""Is the member signed in to a site in their persistent browser profile? (TM4, ON7)

Reads the profile's Chromium cookie database, read-only, for a cookie's *name and
expiry*. Values are never read (they are encrypted anyway and are the member's
session). Fast enough for every console page: one small SQLite query, no browser and
no network.
"""

from __future__ import annotations

import sqlite3
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path

__all__ = ["LINKEDIN_SESSION_COOKIE", "NAUKRI_SESSION_COOKIE", "has_live_cookie"]

LINKEDIN_SESSION_COOKIE = ("linkedin.com", "li_at")
"""LinkedIn's signed-in session cookie: (host, name)."""

NAUKRI_SESSION_COOKIE = ("naukri.com", "nauk_at")
"""Naukri's signed-in session cookie: (host, name)."""

_COOKIE_FILES = ("Default/Network/Cookies", "Default/Cookies")
"""Where Chromium keeps the cookie database (newer versions first)."""

_CHROMIUM_EPOCH = datetime(1601, 1, 1, tzinfo=UTC)


def _chromium_time(moment: datetime) -> int:
    """Microseconds since 1601-01-01, Chromium's cookie clock."""
    return int((moment - _CHROMIUM_EPOCH).total_seconds() * 1_000_000)


def has_live_cookie(profile_dir: Path, host: str, name: str, *, now: datetime) -> bool:
    """True when the profile holds an unexpired cookie ``name`` for ``host`` or one of
    its subdomains. False when there is no profile, no database or it cannot be read."""
    host = host.lower().lstrip(".")
    for relative in _COOKIE_FILES:
        path = profile_dir / relative
        if not path.is_file():
            continue
        # immutable=1: no locks, so a running browser holding the file is no problem.
        uri = f"{path.resolve().as_uri()}?mode=ro&immutable=1"
        try:
            with closing(sqlite3.connect(uri, uri=True, timeout=1.0)) as db:
                row = db.execute(
                    "SELECT 1 FROM cookies WHERE name = ? AND (host_key = ? OR host_key = ? "
                    "OR host_key LIKE ?) AND (has_expires = 0 OR expires_utc > ?) LIMIT 1",
                    (name, host, f".{host}", f"%.{host}", _chromium_time(now)),
                ).fetchone()
        except sqlite3.Error:
            continue
        if row is not None:
            return True
    return False
