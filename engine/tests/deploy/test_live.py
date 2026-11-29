"""Live checks for the deploy module: real Docker Compose, the host's keep-awake helper,
real preflight and a real ``claude -p`` through the supervisor (S2).

Skipped by default (``-m "not live"``). Run with ``uv run pytest -m live
engine/tests/deploy/test_live.py``; each test also skips itself when its tool or token
is missing. The Claude test makes one tiny real model call on the member's own token,
so it runs only when ``SNOOZEHIRE_LIVE_CLAUDE_TOKEN`` is set.
"""

from __future__ import annotations

import json
import os
import shutil
import sys
from pathlib import Path
from typing import cast

import httpx
import pytest

from snoozehire.server.keepawake import acquire
from snoozehire.server.ops import InstallOptions, add_member, compose_argv, install
from snoozehire.server.preflight import run_preflight
from snoozehire.server.runner import SubprocessRunner
from snoozehire.server.state import ServerLayout
from snoozehire.server.supervisor import Supervisor, SupervisorConfig
from tests.deploy.helpers import NOW, SUPERVISOR_TOKEN, FakeRunner, make_run_dirs

pytestmark = pytest.mark.live

LIVE_TOKEN_ENV = "SNOOZEHIRE_LIVE_CLAUDE_TOKEN"
"""A variable name: the member's setup-token for the S2 live check."""


def test_real_compose_accepts_the_generated_files(tmp_path: Path) -> None:
    runner = SubprocessRunner()
    if runner.which("docker") is None:
        pytest.skip("docker is not installed")
    layout = ServerLayout(tmp_path / "srv")
    options = InstallOptions(start=False, require_tailscale=False)
    install(layout, options, FakeRunner(), now=NOW)
    add_member(
        layout, FakeRunner(), member_id="asha", display_name="Asha Test", start=False, now=NOW
    )
    result = runner.run(compose_argv(layout, "config", "--quiet"), cwd=layout.root, timeout_s=120)
    assert result.ok, result.stderr


def test_real_keep_awake_helper_starts_and_stops() -> None:
    hold = acquire("SnoozeHire live test")
    if not hold.active:
        pytest.skip(f"no keep-awake helper here: {hold.detail}")
    hold.release()
    assert not hold.active


def test_real_preflight_reports_without_raising() -> None:
    results = run_preflight(SubprocessRunner(), tailscale=True)
    assert {r.name for r in results} >= {"docker"}
    for result in results:
        assert result.detail


async def test_real_claude_runs_tool_less_through_the_supervisor(tmp_path: Path) -> None:
    """S2: a member ``setup-token`` drives ``claude -p`` with no tools and a clean HOME."""
    token = os.environ.get(LIVE_TOKEN_ENV, "")
    claude = shutil.which("claude")
    if not token or claude is None:
        pytest.skip(f"set {LIVE_TOKEN_ENV} and install the claude CLI to run this")
    dirs = make_run_dirs(tmp_path)
    config = SupervisorConfig(
        member_id="asha",
        token=SUPERVISOR_TOKEN,
        runs_dir=dirs.runs,
        claude_command=(claude,),
        port=0,
        child_path=os.environ.get("PATH", ""),
    )
    supervisor = Supervisor(config)
    await supervisor.start()
    try:
        body = {
            "run_id": "live-s2",
            "argv": [
                "claude",
                "-p",
                "--output-format",
                "json",
                "--max-turns",
                "1",
                "--model",
                "haiku",
                "--tools",
                "",
                "--strict-mcp-config",
            ],
            "env": {
                "HOME": str(dirs.home),
                "USERPROFILE": str(dirs.home),
                "CLAUDE_CONFIG_DIR": str(dirs.config),
                "CLAUDE_CODE_OAUTH_TOKEN": token,
                "DISABLE_AUTOUPDATER": "1",
            },
            "cwd": str(dirs.work),
            "stdin": "Reply with the single word OK.",
            "timeout_s": 120,
        }
        host, port = supervisor.address
        async with httpx.AsyncClient(base_url=f"http://{host}:{port}", trust_env=False) as client:
            response = await client.post(
                "/v1/runs",
                json=body,
                headers={"Authorization": f"Bearer {SUPERVISOR_TOKEN}"},
                timeout=180,
            )
        assert token not in response.text
        reply = cast("dict[str, object]", response.json())
        assert reply["returncode"] == 0, reply["stderr"]
        result = cast("dict[str, object]", json.loads(str(reply["stdout"])))
        assert result.get("type") == "result"
        print(json.dumps(result.get("usage"), indent=2), file=sys.stderr)  # the T7 baseline
    finally:
        await supervisor.close()
