"""``snoozehire mcp serve``: the plugin's read-only stdio MCP server (ADR-0003, ADR-0011).

The subprocess tests start the real command, exactly as Claude Code starts the plugin's
``.mcp.json`` entry, and speak MCP to it over stdin/stdout: ``initialize``,
``tools/list`` and ``tools/call``. Nothing leaves the machine.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
import sys
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, cast

import mcp_types as types
import pytest
from mcp.client.session import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client
from testbed.catalog import job_posting

import snoozehire
from snoozehire.config import StaticConfigProvider
from snoozehire.config.paths import DATABASE_FILE
from snoozehire.contracts.config import SnoozeHireConfig
from snoozehire.contracts.jobs import ParkInfo, ParkReason
from snoozehire.contracts.tools import ToolName
from snoozehire.mcp.conductor import (
    CONDUCTOR_TOOLS,
    NOT_MIGRATED,
    NOT_SET_UP,
    ConductorTools,
    ParkedJobsInput,
    StatusInput,
)
from snoozehire.policy.killswitch import SqlKillSwitch
from snoozehire.store.db import Database
from snoozehire.store.migrations import upgrade
from snoozehire.store.opportunities import SqlOpportunityStore

MEMBER = "local"
TIMEOUT_S = 60.0  # the first import of the engine takes a few seconds


async def _seed(data_dir: Path) -> str:
    """A migrated database with the kill switch engaged and one parked job."""
    db = Database.for_sqlite_file(data_dir / DATABASE_FILE)
    try:
        await upgrade(db)
        await SqlKillSwitch(db).engage(member_id=MEMBER, reason="test stop", actor="test")
        store = SqlOpportunityStore(db)
        created = await store.upsert_posting(
            MEMBER, job_posting("backend-1", "http://acme-careers.localhost:8000")
        )
        await store.park(
            MEMBER,
            created.opportunity.id,
            ParkInfo(reason=ParkReason.NEEDS_ANSWER, detail="notice period?", action="answer"),
        )
        return created.opportunity.id
    finally:
        await db.dispose()


@asynccontextmanager
async def _session(data_dir: Path) -> AsyncGenerator[ClientSession]:
    params = StdioServerParameters(
        command=sys.executable,
        args=["-m", "snoozehire", "mcp", "serve"],
        env={"SNOOZEHIRE_DATA_DIR": str(data_dir)},
        cwd=data_dir,
    )
    async with stdio_client(params) as (read, write), ClientSession(read, write) as session:
        yield session


def _payload(result: types.CallToolResult | types.InputRequiredResult | types.Result) -> Any:
    assert isinstance(result, types.CallToolResult)
    [content] = result.content
    assert isinstance(content, types.TextContent)
    return json.loads(content.text), result.is_error


def _digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


async def test_the_real_command_completes_initialize_and_serves_read_only_tools(
    tmp_path: Path,
) -> None:
    opportunity_id = await _seed(tmp_path)
    before = _digest(tmp_path / DATABASE_FILE)
    async with asyncio.timeout(TIMEOUT_S), _session(tmp_path) as session:
        init = await session.initialize()
        assert isinstance(init, types.InitializeResult)
        assert init.server_info.name == "snoozehire"
        assert init.server_info.version == snoozehire.__version__  # was "" (seen live)

        listed = await session.list_tools()
        names = {tool.name for tool in listed.tools}
        assert names == set(CONDUCTOR_TOOLS) == {"status", "parked_jobs"}
        # None of the engine's job tools (submit, send, act ...) is listed.
        assert not names & {name.value for name in ToolName}
        for tool in listed.tools:
            assert tool.annotations is not None
            assert tool.annotations.read_only_hint is True

        status, failed = _payload(await session.call_tool("status", {}))
        assert failed is False
        assert status["member_id"] == MEMBER
        assert status["kill_switch_engaged"] is True

        parked, failed = _payload(await session.call_tool("parked_jobs", {"limit": 10}))
        assert failed is False
        [job] = parked["jobs"]
        assert job["id"] == opportunity_id
        assert job["reason"] == "needs_answer"
        assert "title" in parked["untrusted_fields"]

        # A side-effect tool cannot be called, even by name.
        refused, failed = _payload(await session.call_tool("submit_application", {}))
        assert failed is True
        assert refused["error"] == "unknown_tool"
        bad, failed = _payload(await session.call_tool("parked_jobs", {"limit": 0}))
        assert failed is True
        assert bad["error"] == "invalid_input"
    # Reading changed nothing: the kill switch is still engaged, the file is identical.
    assert _digest(tmp_path / DATABASE_FILE) == before


async def test_before_setup_the_server_starts_and_never_creates_a_database(
    tmp_path: Path,
) -> None:
    async with asyncio.timeout(TIMEOUT_S), _session(tmp_path) as session:
        await session.initialize()
        payload, failed = _payload(await session.call_tool("status", {}))
    assert failed is True
    assert payload == {"error": "unavailable", "detail": NOT_SET_UP}
    assert not (tmp_path / DATABASE_FILE).exists()


async def test_an_unmigrated_database_is_reported_not_migrated(tmp_path: Path) -> None:
    db = Database.for_sqlite_file(tmp_path / DATABASE_FILE)
    tools = ConductorTools(db, StaticConfigProvider([SnoozeHireConfig(member_id=MEMBER)]), MEMBER)
    try:
        with pytest.raises(Exception, match=re.escape(NOT_MIGRATED)):
            await tools.status(StatusInput())
    finally:
        await db.dispose()


async def test_tools_read_one_member_only(tmp_path: Path) -> None:
    await _seed(tmp_path)
    db = Database.for_sqlite_file(tmp_path / DATABASE_FILE)
    configs = StaticConfigProvider([SnoozeHireConfig(member_id="other")])
    try:
        other = ConductorTools(db, configs, "other")
        status = await other.status(StatusInput())
        parked = await other.parked_jobs(ParkedJobsInput())
    finally:
        await db.dispose()
    assert status["kill_switch_engaged"] is False
    assert cast("list[object]", parked["jobs"]) == []
