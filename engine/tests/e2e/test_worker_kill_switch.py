"""The kill switch in server mode (H7, TM3, TM9): engaging it kills the member's model
run inside **their own** worker, through that worker's run supervisor.

Two real run supervisors (one per member) listen on 127.0.0.1 and start a fake
``claude`` that sleeps, so a step stays running until something kills it. The engine is
built from ``workers.json`` exactly as on the team server, so its driver is a
:class:`~snoozehire.app.workers.WorkerDriver`. Nothing leaves loopback and no model runs.
"""

from __future__ import annotations

import asyncio
import sys
import textwrap
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass
from pathlib import Path

import pytest

from snoozehire.app import Engine, EngineSettings, build_engine
from snoozehire.app.workers import WorkerDriver
from snoozehire.config import StaticConfigProvider
from snoozehire.contracts.config import RunMode, SnoozeHireConfig
from snoozehire.contracts.driver import StepKind, StepResult, StepSpec, StepStatus
from snoozehire.driver.claude_code import CANCELLED, ClaudeCodeSettings
from snoozehire.server.keys import create_text_secret
from snoozehire.server.supervisor import Supervisor, SupervisorConfig
from snoozehire.server.workers import SupervisorProcessRunner, WorkerEndpoint
from tests.deploy.helpers import SUPERVISOR_TOKEN
from tests.spine.fakes import MemorySecretStore

pytestmark = pytest.mark.e2e

MEMBERS = ("asha", "bob")
_IP = {"asha": "127.0.0.2", "bob": "127.0.0.3"}

_SLEEPING_CLAUDE = textwrap.dedent(
    """\
    import sys, time
    sys.stdin.read()
    time.sleep(120)
    print("{}")
    """
)


@dataclass
class Server:
    engine: Engine
    supervisors: dict[str, Supervisor]
    endpoints: dict[str, WorkerEndpoint]
    runs: Path
    secrets: MemorySecretStore
    cancel_calls: list[str]


def _workers_json(endpoints: dict[str, WorkerEndpoint]) -> str:
    rows = ",".join(e.model_dump_json() for e in endpoints.values())
    return f'{{"version": 1, "workers": [{rows}]}}'


@pytest.fixture
async def server(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Server]:
    runs = tmp_path / "runs"
    fake_claude = tmp_path / "sleeping_claude.py"
    fake_claude.write_text(_SLEEPING_CLAUDE, encoding="utf-8")
    supervisors: dict[str, Supervisor] = {}
    endpoints: dict[str, WorkerEndpoint] = {}
    for member in MEMBERS:
        (runs / member).mkdir(parents=True)
        supervisor = Supervisor(
            SupervisorConfig(
                member_id=member,
                token=SUPERVISOR_TOKEN,
                runs_dir=runs / member,
                claude_command=(sys.executable, str(fake_claude)),
                port=0,
            )
        )
        _, port = await supervisor.start()
        supervisors[member] = supervisor
        token_file = tmp_path / "secrets" / f"{member}.token"
        create_text_secret(token_file, SUPERVISOR_TOKEN, overwrite=True)
        endpoints[member] = WorkerEndpoint(
            member_id=member,
            service=f"worker-{member}",
            ip=_IP[member],
            supervisor_url=f"http://127.0.0.1:{port}",
            cdp_url=f"http://{_IP[member]}:9222",
            novnc_url=f"http://{_IP[member]}:6080",
            mcp_url="http://10.89.0.2:8766/mcp",
            runs_dir=str(runs / member),
            token_file=str(token_file),
            vnc_password_file=str(tmp_path / "secrets" / f"{member}.vnc"),
        )
    workers_file = tmp_path / "workers.json"
    workers_file.write_text(_workers_json(endpoints), encoding="utf-8")

    secrets = MemorySecretStore({(m, "claude/token"): f"sk-test-{m}" for m in MEMBERS})
    # Record every remote kill the engine asks a worker supervisor for (H7).
    calls: list[str] = []
    original = SupervisorProcessRunner.cancel_all

    async def spy(runner: SupervisorProcessRunner) -> int:
        calls.append(repr(runner))
        return await original(runner)

    monkeypatch.setattr(SupervisorProcessRunner, "cancel_all", spy)
    engine = build_engine(
        EngineSettings(
            data_dir=tmp_path / "data",
            mode=RunMode.SERVER,
            workers_file=workers_file,
            runs_dir=runs,
        ),
        configs=StaticConfigProvider([SnoozeHireConfig(member_id=m) for m in MEMBERS]),
        secrets=secrets,
        mail=lambda member_id: None,
    )
    await engine.prepare(migrate=False)
    try:
        yield Server(engine, supervisors, endpoints, runs, secrets, calls)
    finally:
        await engine.close()
        for supervisor in supervisors.values():
            await supervisor.close()


def _spec(member_id: str) -> StepSpec:
    return StepSpec(
        kind=StepKind.GENERIC,
        name="doctor.token_check",
        member_id=member_id,
        instructions="Reply with the single word OK.",
        max_turns=1,
        timeout_s=90,
    )


async def _until(condition: Callable[[], bool]) -> None:
    """Poll ``condition`` for up to 15 seconds (the supervisor runs in this loop)."""
    for _ in range(750):
        if condition():
            return
        await asyncio.sleep(0.02)
    raise AssertionError("the condition did not become true in time")


def _cancelled(result: StepResult) -> bool:
    return result.status is StepStatus.ERROR and (result.error or "").startswith(CANCELLED)


async def test_the_kill_switch_kills_the_members_run_in_their_own_worker(server: Server) -> None:
    driver = server.engine.driver
    assert isinstance(driver, WorkerDriver)
    asha = asyncio.create_task(driver.run(_spec("asha")))
    bob = asyncio.create_task(driver.run(_spec("bob")))
    await _until(lambda: all(s.running == 1 for s in server.supervisors.values()))

    await server.engine.policy.kill_switch.engage(member_id="asha", reason="stop", actor="console")

    result = await asyncio.wait_for(asha, 15)
    assert _cancelled(result), result.error
    await _until(lambda: server.supervisors["asha"].running == 0)
    # Only asha's worker supervisor was asked; bob's run keeps going (TM9).
    assert server.cancel_calls == [repr(SupervisorProcessRunner(server.endpoints["asha"]))]
    assert server.supervisors["bob"].running == 1
    assert not bob.done()

    # The global switch reaches every member's worker.
    await server.engine.policy.kill_switch.engage(member_id=None, reason="all", actor="admin")
    assert _cancelled(await asyncio.wait_for(bob, 15))
    await _until(lambda: server.supervisors["bob"].running == 0)


async def test_the_kill_switch_reaches_a_run_left_over_from_an_engine_restart(
    server: Server,
) -> None:
    """A run started by the previous engine process keeps running in the worker after a
    restart; this engine holds no task for it, yet engaging the switch kills it."""
    previous = WorkerDriver(
        ClaudeCodeSettings(runs_root=server.runs), server.secrets, server.endpoints
    )
    orphan = asyncio.create_task(previous.run(_spec("asha")))
    await _until(lambda: server.supervisors["asha"].running == 1)

    await server.engine.policy.kill_switch.engage(member_id="asha", reason="stop", actor="console")

    await _until(lambda: server.supervisors["asha"].running == 0)
    assert len(server.cancel_calls) == 1
    # The supervisor reports the run as cancelled, and the driver says so (H7).
    assert _cancelled(await asyncio.wait_for(orphan, 15))
