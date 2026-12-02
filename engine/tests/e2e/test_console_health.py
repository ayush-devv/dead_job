"""The console's health probe on the real wiring (ON7, TM4).

``live=False`` is what the setup pages use on every click: the store and the LinkedIn
session (a cookie check in the member's profile), never a mailbox login or a model call.
"""

from __future__ import annotations

import sqlite3
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path

from pydantic import SecretStr

from snoozehire.app.console import build_console
from snoozehire.browser.runtime import default_profile_dir
from snoozehire.console.settings import ConsoleSettings
from snoozehire.contracts.config import RunMode
from tests.mail.fakes import MemorySecretStore

_EPOCH = datetime(1601, 1, 1, tzinfo=UTC)


def _laptop(data_dir: Path) -> ConsoleSettings:
    return ConsoleSettings(
        mode=RunMode.LAPTOP,
        data_dir=data_dir,
        session_secret=SecretStr("health-probe-session-secret-0123456789"),
        laptop_token=SecretStr("health-probe-laptop-token-0123456789"),
        laptop_member_id="local",
    )


def _sign_in_to_linkedin(profile: Path) -> None:
    """What a LinkedIn sign-in leaves in Chromium's cookie database (names only)."""
    path = profile / "Default" / "Network" / "Cookies"
    path.parent.mkdir(parents=True)
    expires = datetime.now(UTC) + timedelta(days=300)
    with closing(sqlite3.connect(path)) as db:
        db.execute(
            "CREATE TABLE cookies (host_key TEXT, name TEXT, has_expires INTEGER, "
            "expires_utc INTEGER)"
        )
        db.execute(
            "INSERT INTO cookies VALUES ('.linkedin.com', 'li_at', 1, ?)",
            (int((expires - _EPOCH).total_seconds() * 1_000_000),),
        )
        db.commit()


async def test_local_checks_report_the_linkedin_session(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    console = build_console(_laptop(data_dir), secrets=MemorySecretStore())
    try:
        health = console.deps.health
        before = {h.name: h.ok for h in await health.check("local", live=False)}
        assert before == {"store": True, "linkedin": False, "naukri": False}

        _sign_in_to_linkedin(default_profile_dir(data_dir, "local"))
        after = {h.name: h.ok for h in await health.check("local", live=False)}
        assert after == {"store": True, "linkedin": True, "naukri": False}

        # The server-wide check (admin page) has no member, so no LinkedIn entry.
        assert [h.name for h in await health.check(None)] == ["store"]
    finally:
        await console.engine.close()
