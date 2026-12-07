"""The kill switch stops in-flight work at once (H7), however it is engaged.

A tier-2 model run is the real :class:`ClaudeCodeDriver` around a fake ``claude`` that
blocks until it is killed; it holds a real job token for the engine's MCP tools.

* Engaged in this process (console, WhatsApp, the runtime): the run's process is killed
  and its token revoked before ``engage`` returns, so the step ends at once.
* Engaged from another process (``snoozehire policy kill``): the next tool call is
  refused straight away (every call re-reads the stored switch), and the runtime's
  watcher then kills the run and revokes its token.
* With the durable spine running, either engage also cancels the member's unfinished
  job workflows.

No real model, network beyond loopback, or browser.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
from collections.abc import AsyncIterator, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path

import pytest

from snoozehire.app import Engine, EngineRuntime, EngineSettings, build_engine
from snoozehire.config import StaticConfigProvider
from snoozehire.contracts._base import MemberId
from snoozehire.contracts.driver import ProcessResult, StepKind, StepResult, StepSpec, StepStatus
from snoozehire.contracts.errors import KillSwitchEngaged, ToolAuthError
from snoozehire.contracts.tools import ToolContext, ToolName
from snoozehire.driver.claude_code import CANCELLED
from snoozehire.policy.killswitch import SqlKillSwitch
from snoozehire.store.db import Database
from tests.e2e.conftest import MEMBER, asha_config
from tests.spine.fakes import MemorySecretStore

pytestmark = pytest.mark.e2e


@dataclass
class BlockingClaude:
    """A fake ``claude`` process runner: it reads its job token from the MCP config the
    driver wrote, then runs until it is killed."""

    started: asyncio.Event = field(default_factory=asyncio.Event)
    tokens: list[str] = field(default_factory=list[str])
    killed: int = 0

    async def run(
        self,
        argv: Sequence[str],
        *,
        env: Mapping[str, str],
        cwd: Path,
        stdin: str,
        timeout_s: float,
    ) -> ProcessResult:
        del env, cwd, stdin, timeout_s
        path = Path(argv[list(argv).index("--mcp-config") + 1])
        config = await asyncio.to_thread(path.read_text, encoding="utf-8")
        header = json.loads(config)["mcpServers"]["snoozehire"]["headers"]["Authorization"]
        self.tokens.append(str(header).removeprefix("Bearer "))
        self.started.set()
        try:
            await asyncio.Event().wait()  # a long model run
        except asyncio.CancelledError:
            self.killed += 1
            raise
        return ProcessResult(0, "", "")


def _apply_spec() -> StepSpec:
    return StepSpec(
        kind=StepKind.APPLY,
        name="apply.v1",
        member_id=MEMBER,
        opportunity_id="opp-1",
        instructions="Apply to the job.",
        tools=[ToolName.GET_JOB.value, ToolName.OBSERVE.value],
        max_turns=40,
        timeout_s=1800,
    )


async def _members() -> list[MemberId]:
    return [MEMBER]


@pytest.fixture
async def engine(tmp_path: Path) -> AsyncIterator[tuple[Engine, BlockingClaude]]:
    claude = BlockingClaude()
    built = build_engine(
        EngineSettings(data_dir=tmp_path / "data"),
        configs=StaticConfigProvider([asha_config()]),
        secrets=MemorySecretStore({(MEMBER, "claude/token"): "sk-test-token"}),
        mail=lambda member_id: None,
        adapters=[],
        process_runner=claude,
    )
    await built.prepare(migrate=True)
    await built.start()
    try:
        yield built, claude
    finally:
        await built.close()


async def _running_step(engine: Engine, claude: BlockingClaude) -> asyncio.Task[StepResult]:
    task = asyncio.create_task(engine.driver.run(_apply_spec()))
    await asyncio.wait_for(claude.started.wait(), 5)
    return task


async def test_engage_in_process_kills_the_running_model_run_and_its_token(
    engine: tuple[Engine, BlockingClaude],
) -> None:
    built, claude = engine
    task = await _running_step(built, claude)
    [token] = claude.tokens
    ctx = ToolContext(claims=built.tokens.verify(token))  # the run's token is live

    await built.policy.kill_switch.engage(member_id=MEMBER, reason="stop now", actor="console")

    result = await asyncio.wait_for(task, 5)  # returns at once, not at max-turns/timeout
    assert result.status is StepStatus.ERROR
    assert (result.error or "").startswith(CANCELLED)
    assert claude.killed == 1
    with pytest.raises(ToolAuthError):
        built.tokens.verify(token)
    with pytest.raises(KillSwitchEngaged):  # and no tool answers this member any more
        await built.registry.call(ctx, ToolName.GET_JOB, {})


async def test_engage_from_another_process_refuses_tools_then_the_watcher_halts(
    engine: tuple[Engine, BlockingClaude], tmp_path: Path
) -> None:
    built, claude = engine
    runtime = EngineRuntime(built, members=_members, kill_switch_poll_s=0.05)
    task = await _running_step(built, claude)
    [token] = claude.tokens
    ctx = ToolContext(claims=built.tokens.verify(token))

    other = Database.for_sqlite_file(tmp_path / "data" / "snoozehire.db")  # the CLI process
    try:
        await SqlKillSwitch(other).engage(member_id=MEMBER, reason="cli kill", actor="cli")
    finally:
        await other.dispose()

    # The token is still valid in this process, but every tool call reads the switch.
    built.tokens.verify(token)
    with pytest.raises(KillSwitchEngaged):
        await built.registry.call(ctx, ToolName.OBSERVE, {})

    # The runtime's watcher (one poll of it here) then halts the member's work.
    [acted] = await runtime.check_kill_switch()
    assert (acted.member_id, acted.reason) == (MEMBER, "cli kill")
    result = await asyncio.wait_for(task, 5)
    assert (result.error or "").startswith(CANCELLED)
    assert claude.killed == 1
    with pytest.raises(ToolAuthError):
        built.tokens.verify(token)
    assert await runtime.check_kill_switch() == []  # once per engage


@pytest.mark.slow
async def test_every_engage_cancels_the_members_job_workflows(
    engine: tuple[Engine, BlockingClaude], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    built, _ = engine
    runtime = EngineRuntime(
        built,
        members=_members,
        polling_interval_s=0.05,
        kill_switch_poll_s=0.05,
        extra_config={"scheduler_polling_interval_sec": 0.2},
    )
    halts: list[tuple[MemberId | None, str]] = []
    second = asyncio.Event()
    real_halt = runtime.spine.halt

    async def spy(member_id: MemberId | None, reason: str) -> int:
        halts.append((member_id, reason))
        if len(halts) == 2:
            second.set()
        return await real_halt(member_id, reason)

    monkeypatch.setattr(runtime.spine, "halt", spy)
    await runtime.start()
    try:
        # In this process: the console's or WhatsApp's engage, not runtime.halt.
        await built.policy.kill_switch.engage(member_id=MEMBER, reason="console", actor="x")
        assert halts == [(MEMBER, "console")]
        await built.policy.kill_switch.release(member_id=MEMBER, actor="x")

        # From another process: the watcher finds it.
        other = Database.for_sqlite_file(tmp_path / "data" / "snoozehire.db")
        try:
            await SqlKillSwitch(other).engage(member_id=None, reason="cli", actor="cli")
        finally:
            await other.dispose()
        # A generous deadline: under a parallel test run the watcher's poll and the
        # shared database can be slow; the wait ends as soon as it acts.
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(second.wait(), 20)
        assert halts == [(MEMBER, "console"), (None, "cli")]
        await asyncio.sleep(0.2)
        assert len(halts) == 2  # once per engage, not on every poll
    finally:
        await runtime.stop_kill_switch_watch()
        await runtime.stop_maintenance()
        await runtime.spine.stop()  # the fixture closes the engine


@pytest.mark.slow
async def test_an_engage_the_watcher_halted_first_is_not_halted_again(
    engine: tuple[Engine, BlockingClaude], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Seen under load: the watcher read a stored engage before this process's listener
    ran, and the listener then halted the same engage a second time."""
    built, _ = engine
    runtime = EngineRuntime(built, members=_members, kill_switch_poll_s=3600)
    halts: list[tuple[MemberId | None, str]] = []
    real_halt = runtime.spine.halt

    async def spy(member_id: MemberId | None, reason: str) -> int:
        halts.append((member_id, reason))
        return await real_halt(member_id, reason)

    monkeypatch.setattr(runtime.spine, "halt", spy)
    await runtime.start()
    try:
        other = Database.for_sqlite_file(tmp_path / "data" / "snoozehire.db")
        try:
            await SqlKillSwitch(other).engage(member_id=MEMBER, reason="console", actor="x")
        finally:
            await other.dispose()
        [acted] = await runtime.check_kill_switch()  # the watcher's poll comes first
        await runtime._on_engage(acted)  # pyright: ignore[reportPrivateUsage]  # then the listener

        assert halts == [(MEMBER, "console")]
    finally:
        await runtime.stop_kill_switch_watch()
        await runtime.stop_maintenance()
        await runtime.spine.stop()
