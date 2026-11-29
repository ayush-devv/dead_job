"""The integration wiring (BUILD_BRIEF section 5, item 2): the MCP tool registry, the
CLI groups and the console on the real store."""

from __future__ import annotations

import re
from datetime import timedelta
from pathlib import Path

import httpx
import pytest
from pydantic import SecretStr
from testbed.catalog import job_posting
from typer.testing import CliRunner

from snoozehire.app import EngineSettings, build_engine
from snoozehire.app.console import build_console
from snoozehire.cli import get_app
from snoozehire.config import StaticConfigProvider
from snoozehire.config.paths import DATABASE_FILE
from snoozehire.console.app import create_app
from snoozehire.console.settings import ConsoleSettings
from snoozehire.contracts.config import RunMode
from snoozehire.contracts.driver import FakeDriver
from snoozehire.contracts.jobs import LifecycleState
from snoozehire.contracts.tools import ToolName
from snoozehire.store.db import Database
from snoozehire.store.migrations import upgrade
from tests.e2e.conftest import MEMBER, asha_config
from tests.mail.fakes import MemorySecretStore

pytestmark = pytest.mark.e2e

_CSRF = re.compile(r'name="csrf_token" value="([^"]+)"')
TOKEN = "laptop-token-for-e2e-tests-0123456789abcdef"
SECRET = "session-secret-for-e2e-tests-0123456789abcdefghij"


async def test_every_engine_tool_has_a_handler_and_tokens_scope_them(tmp_path: Path) -> None:
    engine = build_engine(
        EngineSettings(data_dir=tmp_path),
        configs=StaticConfigProvider([asha_config()]),
        driver=FakeDriver(),
    )
    try:
        assert engine.tool_names() == frozenset(ToolName)
        # A job token sees only the tools it was granted (TM9).
        issued = engine.tokens.issue(
            MEMBER, "opp-1", tools=[ToolName.GET_JOB, ToolName.OBSERVE], ttl=timedelta(minutes=5)
        )
        visible = {spec.name for spec in engine.registry.visible_tools(issued.claims)}
        assert visible == {ToolName.GET_JOB, ToolName.OBSERVE}
    finally:
        await engine.close()


def test_cli_discovers_every_module_group(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SNOOZEHIRE_STRICT_CLI", "1")
    result = CliRunner().invoke(get_app(), ["--help"])
    assert result.exit_code == 0, result.output
    for group in (
        "browser",
        "config",
        "console",
        "discovery",
        "mail",
        "mcp",
        "policy",
        "profile",
        "render",
        "scoring",
        "server",
        "store",
        "vault",
    ):
        assert group in result.output, group


async def test_console_runs_on_the_real_store_and_policy(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    db = Database.for_sqlite_file(data_dir / DATABASE_FILE)
    await upgrade(db)  # snoozehire store migrate
    await db.dispose()

    settings = ConsoleSettings(
        mode=RunMode.LAPTOP,
        data_dir=data_dir,
        session_secret=SecretStr(SECRET),
        laptop_token=SecretStr(TOKEN),
        laptop_member_id=MEMBER,
    )
    console = build_console(settings, secrets=MemorySecretStore())
    deps = console.deps
    try:
        posting = job_posting("backend-1", "http://acme-careers.localhost:8000")
        created = await deps.store.upsert_posting(MEMBER, posting)
        await deps.store.transition(
            MEMBER,
            created.opportunity.id,
            LifecycleState.SCREENED_ELIGIBLE,
            reason="screening",
            actor="engine",
        )
        app = create_app(deps, settings)
        transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 50000))
        async with httpx.AsyncClient(
            transport=transport, base_url="http://127.0.0.1:8765", follow_redirects=False
        ) as client:
            signed_in = await client.get(f"/auth?token={TOKEN}")
            assert signed_in.status_code == 303, signed_in.text
            sheet = await client.get("/sheet")
            assert sheet.status_code == 200, sheet.text
            assert posting.title in sheet.text

            controls = await client.get("/controls")
            match = _CSRF.search(controls.text)
            assert match is not None
            killed = await client.post(
                "/controls/kill", data={"csrf_token": match.group(1), "reason": "e2e"}
            )
            assert killed.status_code == 303

        # The console's kill switch is the policy layer's (H7), persisted in SQL.
        assert await deps.policy.kill_switch.is_engaged(MEMBER)
        members = await deps.members.list_members()
        assert [m.id for m in members] == [MEMBER]
        health = await deps.health.check(MEMBER)
        assert any(h.name == "store" and h.ok for h in health)
    finally:
        await console.engine.close()
