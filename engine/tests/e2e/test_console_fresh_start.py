"""A fresh laptop install starts: ``console serve`` creates the schema itself (IN4).

Every other console test migrates the database first, which hid that nothing in the
laptop setup ever ran ``snoozehire store migrate``: the engine's first query
(``kill_switches``) then failed and the console never came up.
"""

from __future__ import annotations

from pathlib import Path

from pydantic import SecretStr

from snoozehire.app.console import build_console
from snoozehire.console.settings import ConsoleSettings
from snoozehire.contracts.config import RunMode
from snoozehire.store.migrations import current_revision, head_revision
from tests.mail.fakes import MemorySecretStore


def _laptop(data_dir: Path) -> ConsoleSettings:
    return ConsoleSettings(
        mode=RunMode.LAPTOP,
        data_dir=data_dir,
        session_secret=SecretStr("fresh-start-session-secret-0123456789"),
        laptop_token=SecretStr("fresh-start-laptop-token-0123456789"),
        laptop_member_id="local",
    )


async def test_a_fresh_laptop_console_creates_the_schema_and_starts(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    console = build_console(_laptop(data_dir), secrets=MemorySecretStore())
    lifespan = console.deps.lifespan
    assert lifespan is not None
    try:
        async with lifespan():
            assert await current_revision(console.engine.db) == head_revision()
            assert not await console.engine.policy.kill_switch.is_engaged("local")
        # A second start on the now-current schema is a no-op migration.
        async with lifespan():
            assert await current_revision(console.engine.db) == head_revision()
    finally:
        await console.engine.close()
