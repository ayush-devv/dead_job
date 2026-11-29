"""Engine <-> worker contract: the engine's supervisor client against a real supervisor
on 127.0.0.1, with the argv and env the spine's Claude Code driver produces (ADR-0001,
ADR-0007, ADR-0011, TM3, TM9, SEC1, H7)."""

from __future__ import annotations

import asyncio
import dataclasses
import json
import socket
import sys
from collections.abc import AsyncIterator
from pathlib import Path
from typing import cast

import pytest

from snoozehire.contracts.errors import DriverError
from snoozehire.server.keys import create_text_secret
from snoozehire.server.supervisor import Supervisor, SupervisorConfig
from snoozehire.server.workers import (
    RemoteRunResult,
    SupervisorProcessRunner,
    WorkerEndpoint,
    WorkerUnavailable,
)
from tests.deploy.helpers import (
    CLAUDE_TOKEN,
    FAKE_CLAUDE,
    SUPERVISOR_TOKEN,
    RunDirs,
    make_run_dirs,
    spine_argv,
    spine_env,
)


def _endpoint(tmp_path: Path, port: int, token: str = SUPERVISOR_TOKEN) -> WorkerEndpoint:
    token_file = tmp_path / "secrets" / "asha.token"
    create_text_secret(token_file, token, overwrite=True)
    return WorkerEndpoint(
        member_id="asha",
        service="worker-asha",
        ip="127.0.0.1",
        supervisor_url=f"http://127.0.0.1:{port}",
        cdp_url="http://127.0.0.1:9222",
        novnc_url="http://127.0.0.1:6080",
        mcp_url="http://127.0.0.1:8766/mcp",
        runs_dir=str(tmp_path / "runs" / "asha"),
        token_file=str(token_file),
        vnc_password_file=str(tmp_path / "secrets" / "asha.vnc"),
    )


@dataclasses.dataclass
class Worker:
    supervisor: Supervisor
    runner: SupervisorProcessRunner
    dirs: RunDirs


@pytest.fixture
async def worker(tmp_path: Path) -> AsyncIterator[Worker]:
    dirs = make_run_dirs(tmp_path)
    config = SupervisorConfig(
        member_id="asha",
        token=SUPERVISOR_TOKEN,
        runs_dir=dirs.runs,
        claude_command=(sys.executable, str(FAKE_CLAUDE)),
        port=0,
    )
    supervisor = Supervisor(config)
    _, port = await supervisor.start()
    try:
        yield Worker(supervisor, SupervisorProcessRunner(_endpoint(tmp_path, port)), dirs)
    finally:
        await supervisor.close()


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def test_result_fields_match_the_driver_process_result() -> None:
    """The spine's ProcessResult has exactly these fields (plus ``cancelled`` here)."""
    names = [f.name for f in dataclasses.fields(RemoteRunResult)]
    assert names[:4] == ["returncode", "stdout", "stderr", "timed_out"]


async def test_a_driver_shaped_run_succeeds_in_the_worker(worker: Worker) -> None:
    result = await worker.runner.run(
        spine_argv(worker.dirs),
        env=spine_env(worker.dirs),
        cwd=worker.dirs.work,
        stdin="Apply to job 1.",
        timeout_s=60,
    )
    assert result.returncode == 0
    assert result.timed_out is False
    assert CLAUDE_TOKEN not in result.stdout + result.stderr
    child = cast("dict[str, object]", json.loads(result.stdout))
    assert child["type"] == "result"
    assert child["usage"] == {"input_tokens": 10, "output_tokens": 5}
    assert "--strict-mcp-config" in cast("list[str]", child["args"])


async def test_a_refused_run_raises_a_driver_error(worker: Worker) -> None:
    env = {**spine_env(worker.dirs), "NODE_OPTIONS": "--require /tmp/evil.js"}
    with pytest.raises(WorkerUnavailable, match=r"refused \(400\).*NODE_OPTIONS") as info:
        await worker.runner.run(
            spine_argv(worker.dirs), env=env, cwd=worker.dirs.work, stdin="x", timeout_s=60
        )
    assert isinstance(info.value, DriverError)
    assert CLAUDE_TOKEN not in str(info.value)


async def test_a_wrong_token_is_refused(worker: Worker, tmp_path: Path) -> None:
    _, port = worker.supervisor.address
    runner = SupervisorProcessRunner(_endpoint(tmp_path, port, token="not-the-token-" + "x" * 20))
    with pytest.raises(WorkerUnavailable, match=r"refused \(401\)"):
        await runner.run(
            spine_argv(worker.dirs),
            env=spine_env(worker.dirs),
            cwd=worker.dirs.work,
            stdin="x",
            timeout_s=60,
        )
    with pytest.raises(WorkerUnavailable, match=r"refused \(401\)"):
        await runner.cancel_all()


async def test_an_unreachable_worker(tmp_path: Path) -> None:
    dirs = make_run_dirs(tmp_path)
    runner = SupervisorProcessRunner(_endpoint(tmp_path, _free_port()), connect_timeout_s=2)
    assert await runner.healthy() is False
    with pytest.raises(WorkerUnavailable, match="unreachable"):
        await runner.run(
            spine_argv(dirs), env=spine_env(dirs), cwd=dirs.work, stdin="x", timeout_s=60
        )


async def test_health_and_kill_switch(worker: Worker) -> None:
    assert await worker.runner.healthy() is True
    task = asyncio.create_task(
        worker.runner.run(
            spine_argv(worker.dirs),
            env=spine_env(worker.dirs),
            cwd=worker.dirs.work,
            stdin="SLEEP 30",
            timeout_s=60,
        )
    )
    for _ in range(500):
        if worker.supervisor.running:
            break
        await asyncio.sleep(0.02)
    assert await worker.runner.cancel_all() == 1
    result = await task
    assert result.cancelled is True
    assert result.returncode != 0


def test_repr_has_no_token(tmp_path: Path) -> None:
    runner = SupervisorProcessRunner(_endpoint(tmp_path, 7070))
    assert SUPERVISOR_TOKEN not in repr(runner)
    assert "asha" in repr(runner)
