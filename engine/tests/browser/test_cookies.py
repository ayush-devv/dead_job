"""The LinkedIn signed-in check reads cookie names and expiry from the profile (TM4)."""

from __future__ import annotations

import sqlite3
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from snoozehire.browser.cookies import LINKEDIN_SESSION_COOKIE, has_live_cookie

NOW = datetime(2026, 12, 1, 0, 30, tzinfo=UTC)
HOST, NAME = LINKEDIN_SESSION_COOKIE
_EPOCH = datetime(1601, 1, 1, tzinfo=UTC)


def _chromium(moment: datetime) -> int:
    return int((moment - _EPOCH).total_seconds() * 1_000_000)


def _profile(
    tmp: Path,
    rows: list[tuple[str, str, int, datetime]],
    *,
    relative: str = "Default/Network/Cookies",
) -> Path:
    """A profile whose cookie database holds ``(host_key, name, has_expires, expires)``
    rows, in the columns Chromium uses."""
    profile = tmp / "profile"
    path = profile / relative
    path.parent.mkdir(parents=True)
    with closing(sqlite3.connect(path)) as db:
        db.execute(
            "CREATE TABLE cookies (host_key TEXT, name TEXT, value TEXT, "
            "encrypted_value BLOB, has_expires INTEGER, expires_utc INTEGER)"
        )
        db.executemany(
            "INSERT INTO cookies VALUES (?, ?, '', x'00', ?, ?)",
            [(h, n, e, _chromium(t)) for h, n, e, t in rows],
        )
        db.commit()
    return profile


@pytest.mark.parametrize(
    ("rows", "expected"),
    [
        ([(".linkedin.com", NAME, 1, NOW + timedelta(days=300))], True),
        ([(".www.linkedin.com", NAME, 1, NOW + timedelta(days=1))], True),
        ([(".linkedin.com", NAME, 1, NOW - timedelta(seconds=1))], False),  # expired
        ([(".linkedin.com", "lang", 1, NOW + timedelta(days=1))], False),  # other cookie
        ([(".notlinkedin.com", NAME, 1, NOW + timedelta(days=1))], False),  # other site
        ([], False),
    ],
)
def test_signed_in_only_with_an_unexpired_session_cookie(
    tmp_path: Path, rows: list[tuple[str, str, int, datetime]], expected: bool
) -> None:
    assert has_live_cookie(_profile(tmp_path, rows), HOST, NAME, now=NOW) is expected


def test_older_chromium_cookie_location(tmp_path: Path) -> None:
    rows = [(".linkedin.com", NAME, 1, NOW + timedelta(days=30))]
    profile = _profile(tmp_path, rows, relative="Default/Cookies")
    assert has_live_cookie(profile, HOST, NAME, now=NOW)


def test_no_profile_or_unreadable_database_is_not_signed_in(tmp_path: Path) -> None:
    assert not has_live_cookie(tmp_path / "missing", HOST, NAME, now=NOW)
    broken = tmp_path / "broken" / "Default" / "Network" / "Cookies"
    broken.parent.mkdir(parents=True)
    broken.write_bytes(b"not a database")
    assert not has_live_cookie(tmp_path / "broken", HOST, NAME, now=NOW)
