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
from snoozehire.config.paths import DATABASE_FILE, member_dir
from snoozehire.console.app import create_app
from snoozehire.console.settings import ConsoleSettings
from snoozehire.contracts.config import RunMode
from snoozehire.contracts.connectors import NotificationKind
from snoozehire.contracts.driver import FakeDriver
from snoozehire.contracts.jobs import LifecycleState
from snoozehire.contracts.policy import PauseReason
from snoozehire.contracts.tools import ToolName
from snoozehire.spine.apply import AgentApplyExecutor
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


async def test_tier2_fallback_writes_x6_proposals_to_the_member_folder(tmp_path: Path) -> None:
    """X6/B2: the engine's tier-2 fallback has the learning loop on, writing only to
    ``<data>/members/<id>/proposals`` (never the repository)."""
    engine = build_engine(
        EngineSettings(data_dir=tmp_path),
        configs=StaticConfigProvider([asha_config()]),
        driver=FakeDriver(),
    )
    try:
        fallback = engine.executor.fallback
        assert isinstance(fallback, AgentApplyExecutor)
        factory = fallback.proposals
        assert factory is not None
        assert factory(MEMBER).out_dir == member_dir(tmp_path, MEMBER) / "proposals"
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
        "doctor",  # a top-level command (ON7)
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
        # E6/H7: the policy's own alert reaches the console log once (no second one from
        # the controls) and is offered to the email channel.
        assert deps.dispatcher is not None
        assert deps.dispatcher.channel_names == ("email",)
        kills = [
            r
            for r in await deps.notifications.recent(MEMBER)
            if r.notification.kind is NotificationKind.KILL_SWITCH
        ]
        assert sorted(r.channel for r in kills) == ["console", "email"]
        email = next(r for r in kills if r.channel == "email")
        assert email.detail == "mail_not_configured"  # no Gmail set up in this test
        # An engine auto-pause (S7 LinkedIn warning) is notified through the same relay.
        await console.engine.policy.pause(MEMBER, None, PauseReason.LINKEDIN_WARNING, "e2e")
        pauses = [
            r.channel
            for r in await deps.notifications.recent(MEMBER)
            if r.notification.kind is NotificationKind.PAUSED
        ]
        assert sorted(pauses) == ["console", "email"]
        members = await deps.members.list_members()
        assert [m.id for m in members] == [MEMBER]
        health = await deps.health.check(MEMBER)
        assert any(h.name == "store" and h.ok for h in health)
    finally:
        await console.engine.close()


async def test_server_mode_reads_members_and_tool_settings_from_deploy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``snoozehire server member add`` writes ``data/server.yaml``; the console in the
    engine container must see those members (TM5, TM6) and bind the tool server where
    the compose file says (ADR-0011)."""
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    (data_dir / "server.yaml").write_text(
        "server_concurrency: 3\n"
        "members:\n"
        "- {id: asha, display_name: Asha Test, role: admin, tailscale_login: asha@example.com}\n"
        "- {id: ravi, display_name: Ravi Test, role: member, active: false}\n",
        "utf-8",
    )
    monkeypatch.setenv("SNOOZEHIRE_SERVER_CONFIG", str(data_dir / "server.yaml"))
    monkeypatch.setenv("SNOOZEHIRE_MCP_HOST", "0.0.0.0")  # noqa: S104 - internal networks
    monkeypatch.setenv("SNOOZEHIRE_MCP_PORT", "8766")
    monkeypatch.setenv("SNOOZEHIRE_MCP_ALLOWED_HOSTS", "10.89.1.2:8766,10.89.2.2:8766")
    settings = ConsoleSettings(
        mode=RunMode.SERVER, data_dir=data_dir, session_secret=SecretStr(SECRET)
    )
    console = build_console(settings, secrets=MemorySecretStore())
    try:
        members = await console.deps.members.list_members()
        assert [m.id for m in members] == ["asha", "ravi"]
        login = await console.deps.members.by_login("asha@example.com")
        assert login is not None
        assert login.id == "asha"
        engine_settings = console.engine.settings
        assert (engine_settings.tool_host, engine_settings.tool_port) == ("0.0.0.0", 8766)  # noqa: S104
        assert engine_settings.tool_allowed_hosts == ["10.89.1.2:8766", "10.89.2.2:8766"]
    finally:
        await console.engine.close()
