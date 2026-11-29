"""Team server member isolation (TM9, ADR-0007, ADR-0011): with ``workers.json`` the
engine routes every member's browser and model runs to **that member's** worker.

Two real run supervisors (one per member) listen on 127.0.0.1 and start a fake
``claude`` that answers with the MCP URL it was given. Each supervisor refuses a run
whose directory is outside its own member's runs folder, so a step that succeeds went
to its own member's worker. Nothing leaves loopback.
"""

from __future__ import annotations

import sys
import textwrap
from collections.abc import AsyncIterator
from dataclasses import dataclass
from pathlib import Path

import pytest

from snoozehire.app import Engine, EngineSettings, build_engine
from snoozehire.app.sessions import BrowserSessionFactory, SessionServices
from snoozehire.app.workers import WORKER_UNAVAILABLE, WorkerDriver
from snoozehire.browser.settings import BrowserMode, BrowserSettings
from snoozehire.config import StaticConfigProvider
from snoozehire.contracts.config import RunMode, SnoozeHireConfig
from snoozehire.contracts.driver import StepKind, StepSpec, StepStatus
from snoozehire.contracts.errors import MemberScopeViolation
from snoozehire.driver.claude_code import ClaudeCodeDriver, ClaudeCodeSettings
from snoozehire.server.keys import create_text_secret
from snoozehire.server.supervisor import Supervisor, SupervisorConfig
from snoozehire.server.workers import SupervisorProcessRunner, WorkerEndpoint, WorkerUnavailable
from tests.contracts.fakes import InMemoryOpportunityStore, InMemoryPolicy
from tests.deploy.helpers import SUPERVISOR_TOKEN
from tests.spine.fakes import MemorySecretStore

pytestmark = pytest.mark.e2e

MEMBERS = ("asha", "bob")
_IP = {"asha": "127.0.0.2", "bob": "127.0.0.3"}
"""Distinct CDP hosts per worker (loopback addresses; never connected to here)."""
_ENGINE_IP = {"asha": "10.89.1.2", "bob": "10.89.2.2"}
"""The engine's address on each member's worker network (``workers.json`` mcp_url)."""

_FAKE_CLAUDE = textwrap.dedent(
    """\
    import json, sys
    args = sys.argv[1:]
    url = ""
    if "--mcp-config" in args:
        with open(args[args.index("--mcp-config") + 1], encoding="utf-8") as fh:
            url = json.load(fh)["mcpServers"]["snoozehire"]["url"]
    sys.stdin.read()
    print(json.dumps({"type": "result", "subtype": "success", "is_error": False,
                      "result": url, "num_turns": 1,
                      "usage": {"input_tokens": 1, "output_tokens": 1}}))
    """
)


@dataclass
class Server:
    engine: Engine
    supervisors: dict[str, Supervisor]
    endpoints: dict[str, WorkerEndpoint]


def _workers_json(endpoints: dict[str, WorkerEndpoint]) -> str:
    rows = ",".join(e.model_dump_json() for e in endpoints.values())
    return f'{{"version": 1, "workers": [{rows}]}}'


@pytest.fixture
async def server(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Server]:
    runs = tmp_path / "runs"
    fake_claude = tmp_path / "fake_claude.py"
    fake_claude.write_text(_FAKE_CLAUDE, encoding="utf-8")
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
            mcp_url=f"http://{_ENGINE_IP[member]}:8766/mcp",
            runs_dir=str(runs / member),
            token_file=str(token_file),
            vnc_password_file=str(tmp_path / "secrets" / f"{member}.vnc"),
        )
    workers_file = tmp_path / "workers.json"
    workers_file.write_text(_workers_json(endpoints), encoding="utf-8")
    monkeypatch.setenv("SNOOZEHIRE_WORKERS_FILE", str(workers_file))
    monkeypatch.setenv("SNOOZEHIRE_RUNS_DIR", str(runs))
    settings = EngineSettings.from_env(tmp_path / "data", mode=RunMode.SERVER)
    assert settings.workers_file == workers_file
    engine = build_engine(
        settings,
        configs=StaticConfigProvider([SnoozeHireConfig(member_id=m) for m in MEMBERS]),
        secrets=MemorySecretStore({(m, "claude/token"): f"sk-test-{m}" for m in MEMBERS}),
        mail=lambda member_id: None,
    )
    await engine.start()  # the tool server tool-using runs are granted access to
    try:
        yield Server(engine, supervisors, endpoints)
    finally:
        await engine.close()
        for supervisor in supervisors.values():
            await supervisor.close()


def _spec(member_id: str, *, tools: bool = False) -> StepSpec:
    return StepSpec(
        kind=StepKind.APPLY if tools else StepKind.GENERIC,
        name="apply.v1" if tools else "doctor.token_check",
        member_id=member_id,
        opportunity_id="opp-1" if tools else None,
        instructions="Reply with the single word OK.",
        tools=["get_job"] if tools else [],
        max_turns=1,
        timeout_s=60,
    )


def test_each_members_browser_attaches_to_their_own_worker(server: Server) -> None:
    sessions = server.engine.sessions
    asha, bob = (sessions.browser_settings(m) for m in MEMBERS)
    assert (asha.mode, bob.mode) == (BrowserMode.CDP, BrowserMode.CDP)
    assert asha.cdp_url == server.endpoints["asha"].cdp_url
    assert bob.cdp_url == server.endpoints["bob"].cdp_url
    assert asha.cdp_url != bob.cdp_url
    with pytest.raises(WorkerUnavailable):  # no worker: refused, never a shared browser
        sessions.browser_settings("carol")


async def test_each_members_model_runs_go_to_their_own_worker(server: Server) -> None:
    driver = server.engine.driver
    assert isinstance(driver, WorkerDriver)
    endpoints = {m: driver.endpoint_for(m) for m in MEMBERS}
    assert {m: e.supervisor_url for m, e in endpoints.items() if e is not None} == {
        m: server.endpoints[m].supervisor_url for m in MEMBERS
    }
    # Each supervisor only accepts runs inside its own member's folder, so a run that
    # succeeds ran in its own member's worker ...
    for member in MEMBERS:
        result = await driver.run(_spec(member))
        assert result.status is StepStatus.OK, result.error
    # ... and a run sent to another member's worker is refused there.
    runs_dir = server.engine.settings.runs_dir
    assert runs_dir is not None
    misrouted = ClaudeCodeDriver(
        ClaudeCodeSettings(runs_root=runs_dir),
        MemorySecretStore({("asha", "claude/token"): "sk-test-asha"}),
        runner=SupervisorProcessRunner(server.endpoints["bob"]),
    )
    with pytest.raises(WorkerUnavailable):
        await misrouted.run(_spec("asha"))
    # A run with engine tools reaches the engine at the address its own worker uses
    # (the engine binds 0.0.0.0 on the server; that is the worker's own loopback).
    for member in MEMBERS:
        result = await driver.run(_spec(member, tools=True))
        assert result.status is StepStatus.OK, result.error
        assert result.text == server.endpoints[member].mcp_url
    assert server.engine.tokens.active_count == 0  # every grant was released
    carol = await driver.run(_spec("carol"))
    assert carol.status is StepStatus.ERROR
    assert (carol.error or "").startswith(WORKER_UNAVAILABLE)


async def test_one_cdp_endpoint_is_never_attached_for_two_members(tmp_path: Path) -> None:
    """Even a single global ``cdp_url`` cannot put member B in member A's browser."""
    shared = BrowserSettings(mode=BrowserMode.CDP, cdp_url="http://10.89.1.2:9222")
    factory = BrowserSessionFactory(
        SessionServices(
            policy=InMemoryPolicy(),
            store=InMemoryOpportunityStore(),
            evidence_root=tmp_path / "evidence",
            settings=shared,
        ),
        data_dir=tmp_path,
    )
    factory.claim_cdp("asha", shared)
    factory.claim_cdp("asha", shared)  # the owner may attach again
    with pytest.raises(MemberScopeViolation):
        factory.claim_cdp("bob", shared)
    with pytest.raises(MemberScopeViolation):  # refused before any browser starts
        await factory.runtime("bob")
