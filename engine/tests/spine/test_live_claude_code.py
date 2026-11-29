"""Live checks of the real ``claude -p`` (spike S2). Skipped unless run with ``-m live``.

Needs the ``claude`` CLI on PATH and a member token from ``claude setup-token`` in the
environment variable ``SNOOZEHIRE_LIVE_CLAUDE_TOKEN``. These tests make real model
calls with that token, so they never run in CI.
"""

from __future__ import annotations

import os
import shutil
from collections.abc import AsyncIterator
from pathlib import Path

import pytest
from pydantic import BaseModel

from snoozehire.contracts.driver import ModelTier, StepKind, StepSpec, StepStatus
from snoozehire.contracts.jobs import PortalKind
from snoozehire.contracts.tools import GetJobOutput
from snoozehire.driver import ClaudeCodeDriver, ClaudeCodeSettings
from snoozehire.mcp import (
    ActiveRuns,
    EngineToolAccess,
    EngineToolServer,
    HandlerRegistry,
    JobTokenService,
    register_spine_tools,
)
from tests.spine.fakes import MemorySecretStore

pytestmark = [
    pytest.mark.live,
    pytest.mark.skipif(
        not os.environ.get("SNOOZEHIRE_LIVE_CLAUDE_TOKEN") or shutil.which("claude") is None,
        reason="needs the claude CLI and SNOOZEHIRE_LIVE_CLAUDE_TOKEN",
    ),
]


class Answer(BaseModel):
    answer: str


def _driver(tmp_path: Path, access: EngineToolAccess | None = None) -> ClaudeCodeDriver:
    token = os.environ["SNOOZEHIRE_LIVE_CLAUDE_TOKEN"]
    secrets = MemorySecretStore({("asha", "claude/token"): token})
    settings = ClaudeCodeSettings(runs_root=tmp_path / "runs")
    return ClaudeCodeDriver(settings, secrets, tool_access=access)


async def test_live_token_check(tmp_path: Path) -> None:
    health = await _driver(tmp_path).check("asha")
    assert health.ok, health.detail


async def test_live_structured_output_and_baseline(tmp_path: Path) -> None:
    spec = StepSpec(
        kind=StepKind.GENERIC,
        name="live.structured",
        member_id="asha",
        instructions="Answer the question in the input.",
        input={"question": "What is 2 + 3? Answer with digits only."},
        output_schema=StepSpec.schema_for(Answer),
        model_tier=ModelTier.CHEAP,
        max_turns=2,
    )
    result = await _driver(tmp_path).run(spec)
    assert result.status is StepStatus.OK, result.error
    assert result.parse(Answer).answer.strip() == "5"
    # T7: a clean config keeps the baseline context small.
    assert result.usage.total_input_tokens <= 40_000 * max(result.usage.turns, 1)


@pytest.fixture
async def server() -> AsyncIterator[tuple[EngineToolServer, ActiveRuns]]:
    tokens, runs = JobTokenService(), ActiveRuns()
    registry = HandlerRegistry()
    register_spine_tools(registry, runs)
    srv = EngineToolServer(registry, tokens)
    await srv.start()
    yield srv, runs
    await srv.stop()


async def test_live_one_tool_round_trip(
    tmp_path: Path, server: tuple[EngineToolServer, ActiveRuns]
) -> None:
    srv, runs = server
    access = EngineToolAccess(srv.tokens, runs, lambda: srv.url)
    job = GetJobOutput(
        opportunity_id="opp-live",
        title="Backend Engineer II",
        company="Acme Careers Testbed",
        apply_url="http://127.0.0.1:8000/jobs/backend-1",
        portal=PortalKind.TESTBED,
        allowed_hosts=["127.0.0.1"],
    )
    spec = StepSpec(
        kind=StepKind.GENERIC,
        name="live.get_job",
        member_id="asha",
        opportunity_id="opp-live",
        instructions="Call the get_job tool once and report the company name.",
        tools=["get_job"],
        output_schema=StepSpec.schema_for(Answer),
        model_tier=ModelTier.CHEAP,
        max_turns=4,
    )
    with access.staged("asha", "opp-live", job=job):
        result = await _driver(tmp_path, access).run(spec)
    assert result.status is StepStatus.OK, result.error
    assert "Acme" in result.parse(Answer).answer
