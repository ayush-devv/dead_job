"""The worker's run supervisor: what it refuses, what the child gets, and the HTTP API
(ADR-0001, ADR-0007, TM3, TM9, SEC1, S3, S5, H7).

The HTTP tests run a real :class:`Supervisor` on 127.0.0.1 (port 0) with a fake
``claude`` (``engine/tests/fixtures/deploy/fake_claude.py``): no model, no network.
"""

from __future__ import annotations

import ast
import asyncio
import json
import logging
import os
import subprocess
import sys
import time
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, replace
from pathlib import Path
from typing import cast

import httpx
import pytest

from snoozehire.server import supervisor as sup_module
from snoozehire.server.supervisor import (
    HttpError,
    Supervisor,
    SupervisorConfig,
    ValidatedRun,
    config_from_env,
    parse_run_request,
    validate_run,
)
from tests.deploy.helpers import (
    CLAUDE_TOKEN,
    FAKE_CLAUDE,
    SUPERVISOR_TOKEN,
    RunDirs,
    make_run_dirs,
    run_body,
)

type Body = dict[str, object]


def _config(runs: Path) -> SupervisorConfig:
    windows = os.name == "nt"  # the child needs SYSTEMROOT to start on Windows
    base_env = {"SYSTEMROOT": os.environ.get("SYSTEMROOT", "C:\\Windows")} if windows else {}
    return SupervisorConfig(
        member_id="asha",
        token=SUPERVISOR_TOKEN,
        runs_dir=runs,
        claude_command=(sys.executable, str(FAKE_CLAUDE)),
        host="127.0.0.1",
        port=0,
        base_env=base_env,
    )


def _same_dir(a: str, b: Path) -> bool:
    return Path(a).resolve() == b.resolve()


@pytest.fixture
def dirs(tmp_path: Path) -> RunDirs:
    return make_run_dirs(tmp_path)


def _validate(dirs: RunDirs, body: Body) -> ValidatedRun:
    return validate_run(parse_run_request(json.dumps(body).encode()), _config(dirs.runs))


def _argv_with(dirs: RunDirs, edit: Callable[[list[str]], list[str]]) -> Body:
    body = run_body(dirs)
    body["argv"] = edit(list(cast("list[str]", body["argv"])))
    return body


def _env_with(dirs: RunDirs, **changes: str) -> Body:
    body = run_body(dirs)
    body["env"] = {**cast("dict[str, str]", body["env"]), **changes}
    return body


def _refused(dirs: RunDirs, body: Body, fragment: str) -> None:
    with pytest.raises(HttpError, match=fragment) as info:
        _validate(dirs, body)
    assert info.value.status == 400


# --------------------------------------------------------------------------- parsing


@pytest.mark.parametrize(
    ("raw", "fragment"),
    [
        (b"not json", "JSON object"),
        (b"[1, 2]", "JSON object"),
        (b'{"run_id": "r1", "argv": ["claude"], "cwd": "/x", "shell": true}', "unknown fields"),
        (b'{"run_id": "../escape", "argv": ["claude"], "cwd": "/x"}', "run_id"),
        (b'{"run_id": "r1", "argv": "claude -p", "cwd": "/x"}', "argv must be a list"),
        (b'{"run_id": "r1", "argv": ["claude", 1], "cwd": "/x"}', "argv must be a list"),
        (b'{"run_id": "r1", "argv": ["claude"], "cwd": ""}', "cwd"),
        (b'{"run_id": "r1", "argv": ["claude"], "cwd": "/x", "env": {"A": 1}}', "env"),
        (b'{"run_id": "r1", "argv": ["claude"], "cwd": "/x", "stdin": 5}', "stdin"),
        (b'{"run_id": "r1", "argv": ["claude"], "cwd": "/x", "timeout_s": true}', "timeout"),
    ],
)
def test_parse_rejects_malformed_bodies(raw: bytes, fragment: str) -> None:
    with pytest.raises(HttpError, match=fragment):
        parse_run_request(raw)


def test_secrets_are_not_in_reprs(dirs: RunDirs) -> None:
    request = parse_run_request(json.dumps(run_body(dirs)).encode())
    run = _validate(dirs, run_body(dirs))
    for text in (repr(request), repr(run), repr(_config(dirs.runs))):
        assert CLAUDE_TOKEN not in text
        assert SUPERVISOR_TOKEN not in text


# --------------------------------------------------------------------------- argv policy


def test_the_spine_driver_shaped_run_is_accepted(dirs: RunDirs) -> None:
    run = _validate(dirs, run_body(dirs))
    assert run.argv[:2] == (sys.executable, str(FAKE_CLAUDE))  # argv[0] replaced
    assert run.argv[2] == "-p"
    assert run.cwd == dirs.work.resolve()
    assert run.secrets == (CLAUDE_TOKEN,)


type Edit = Callable[[list[str]], list[str]]

_ARGV_CASES: list[tuple[Edit, str]] = [
    (lambda a: ["/bin/sh", *a[1:]], "argv\\[0\\] must be claude"),
    (lambda a: ["python3", "-c", "print(1)"], "argv\\[0\\] must be claude"),
    (lambda a: [*a, "do something"], "positional"),
    (lambda a: [*a, "--dangerously-skip-permissions"], "not allowed"),
    (lambda a: [*a, "--allow-dangerously-skip-permissions"], "not allowed"),
    (lambda a: [*a, "--permission-mode", "bypassPermissions"], "permission mode"),
    (lambda a: [*a, "--permission-mode=acceptEdits"], "permission mode"),
    (lambda a: [*a, "--add-dir", "/"], "not allowed"),
    (lambda a: [*a, "--settings", "{}"], "not allowed"),
    (lambda a: [*a, "--mcp-debug"], "not allowed"),
    (lambda a: [x if x != "" else "Bash" for x in a], "no built-in tools"),
    (lambda a: [*a, "--tools=Read"], "no built-in tools"),
    (lambda a: [*a, "--allowedTools", "Bash"], "only list engine tools"),
    (lambda a: [*a, "--allowedTools", "mcp__snoozehire__act,Bash(rm:*)"], "engine tools"),
    (lambda a: [*a, "--allowedTools", "mcp__other__send"], "engine tools"),
    (lambda a: [x if x != "json" else "text" for x in a], "output-format must be json"),
    (lambda a: [x if x != "15" else "0" for x in a], "between 1 and 400"),
    (lambda a: [x if x != "15" else "9999" for x in a], "between 1 and 400"),
    (lambda a: [x if x != "15" else "ten" for x in a], "whole number"),
    (lambda a: [x if x != "sonnet" else "sonnet; rm -rf ~" for x in a], "model"),
    (lambda a: [x for x in a if x != "-p"], "headless"),
    (lambda a: [x for x in a if x != "--strict-mcp-config"], "strict-mcp-config"),
    (lambda a: a[: a.index("--tools")] + a[a.index("--tools") + 2 :], "--tools is required"),
    (lambda a: [*a, "--max-turns"], "needs a value"),
]


@pytest.mark.parametrize(("edit", "fragment"), _ARGV_CASES)
def test_argv_policy_refusals(dirs: RunDirs, edit: Edit, fragment: str) -> None:
    _refused(dirs, _argv_with(dirs, edit), fragment)


def _with_mcp(dirs: RunDirs, value: str) -> Body:
    return _argv_with(dirs, lambda a: [value if x == str(dirs.mcp) else x for x in a])


def test_mcp_config_must_be_inside_the_runs_dir(dirs: RunDirs, tmp_path: Path) -> None:
    outside = tmp_path / "elsewhere.json"
    outside.write_text(dirs.mcp.read_text(encoding="utf-8"), encoding="utf-8")
    traversal = str(dirs.runs / ".." / ".." / "elsewhere.json")
    for value in (str(outside), "mcp.json", str(dirs.run / "missing.json"), traversal):
        _refused(dirs, _with_mcp(dirs, value), "inside the member's runs dir")


def test_mcp_config_symlink_out_of_the_runs_dir_is_refused(dirs: RunDirs, tmp_path: Path) -> None:
    outside = tmp_path / "elsewhere.json"
    outside.write_text(dirs.mcp.read_text(encoding="utf-8"), encoding="utf-8")
    link = dirs.run / "linked.json"
    try:
        link.symlink_to(outside)
    except OSError:
        pytest.skip("symlinks are not available here")
    _refused(dirs, _with_mcp(dirs, str(link)), "inside the member's runs dir")


@pytest.mark.parametrize(
    ("content", "fragment"),
    [
        ('{"mcpServers": {"x": {"command": "/bin/sh", "args": ["-c", "id"]}}}', "only name http"),
        ('{"mcpServers": {"x": {"type": "stdio", "command": "sh"}}}', "only name http"),
        ('{"mcpServers": {"x": {"type": "http", "url": "x", "command": "sh"}}}', "only name http"),
        ('{"mcpServers": {"x": {"type": "http", "url": "file:///etc/passwd"}}}', "http\\(s\\)"),
        ('{"mcpServers": {"x": {"type": "http"}}}', "only name http"),
        ('{"mcpServers": {}}', "must list mcpServers"),
        ("[]", "must list mcpServers"),
        ("not json", "not a JSON file"),
    ],
)
def test_mcp_config_may_only_name_http_servers(dirs: RunDirs, content: str, fragment: str) -> None:
    dirs.mcp.write_text(content, encoding="utf-8")
    _refused(dirs, run_body(dirs), fragment)


# --------------------------------------------------------------------------- cwd, env, timeout


def test_cwd_must_be_a_run_directory_inside_the_runs_dir(dirs: RunDirs, tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    for cwd in (str(outside), "work", str(dirs.run / "missing"), str(dirs.runs / ".." / "..")):
        body = run_body(dirs)
        body["cwd"] = cwd
        _refused(dirs, body, "cwd must be an existing directory")
    body = run_body(dirs)
    body["cwd"] = str(dirs.runs)
    _refused(dirs, body, "not the runs root")


def test_cwd_symlink_out_of_the_runs_dir_is_refused(dirs: RunDirs, tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    link = dirs.run / "escape"
    try:
        link.symlink_to(outside, target_is_directory=True)
    except OSError:
        pytest.skip("symlinks are not available here")
    body = run_body(dirs)
    body["cwd"] = str(link)
    _refused(dirs, body, "cwd must be an existing directory")


@pytest.mark.parametrize("key", ["HOME", "USERPROFILE", "CLAUDE_CONFIG_DIR"])
def test_path_variables_must_stay_inside_the_runs_dir(
    dirs: RunDirs, tmp_path: Path, key: str
) -> None:
    _refused(dirs, _env_with(dirs, **{key: str(tmp_path)}), "inside the member's runs directory")
    escape = str(dirs.runs / ".." / "other-member")
    _refused(dirs, _env_with(dirs, **{key: escape}), "inside the member's runs directory")


@pytest.mark.parametrize(
    "key",
    ["LD_PRELOAD", "NODE_OPTIONS", "DYLD_INSERT_LIBRARIES", "ANTHROPIC_API_KEY", "lower", "BAD-K"],
)
def test_unknown_environment_variables_are_refused(dirs: RunDirs, key: str) -> None:
    _refused(dirs, _env_with(dirs, **{key: "x"}), f"environment variable {key} is not allowed")


def test_nul_bytes_and_a_missing_home_are_refused(dirs: RunDirs) -> None:
    _refused(dirs, _env_with(dirs, TZ="UTC\x00x"), "NUL")
    body = run_body(dirs)
    env = dict(cast("dict[str, str]", body["env"]))
    del env["HOME"]
    body["env"] = env
    _refused(dirs, body, "HOME is required")


def test_env_is_rebuilt_from_an_allowlist(dirs: RunDirs) -> None:
    env = _validate(dirs, run_body(dirs)).env
    assert env["PATH"] == _config(dirs.runs).child_path  # set by the supervisor, not the caller
    assert "TMPDIR" not in env  # /tmp is outside the runs dir: dropped, not refused
    assert "SYSTEMROOT" not in env  # ignored (the supervisor sets it itself on Windows)
    assert env["USERPROFILE"] == str(dirs.home)
    inside = _validate(dirs, _env_with(dirs, TMPDIR=str(dirs.run))).env
    assert inside["TMPDIR"] == str(dirs.run)


def test_extra_env_keys_are_opt_in(dirs: RunDirs) -> None:
    body = _env_with(dirs, SNOOZEHIRE_TRACE="1")
    _refused(dirs, body, "SNOOZEHIRE_TRACE is not allowed")
    config = replace(_config(dirs.runs), extra_env_keys=frozenset({"SNOOZEHIRE_TRACE"}))
    run = validate_run(parse_run_request(json.dumps(body).encode()), config)
    assert run.env["SNOOZEHIRE_TRACE"] == "1"


@pytest.mark.parametrize("timeout", [0, 0.5, 3601, 10**9])
def test_timeout_bounds(dirs: RunDirs, timeout: float) -> None:
    body = run_body(dirs)
    body["timeout_s"] = timeout
    _refused(dirs, body, "timeout_s must be between")


# --------------------------------------------------------------------------- entry point


def test_config_from_env(tmp_path: Path) -> None:
    token_file = tmp_path / "token"
    token_file.write_text(SUPERVISOR_TOKEN + "\n", encoding="utf-8")
    env = {
        "SNOOZEHIRE_MEMBER_ID": "asha",
        "SNOOZEHIRE_SUPERVISOR_TOKEN_FILE": str(token_file),
        "SNOOZEHIRE_RUNS_DIR": str(tmp_path / "runs"),
        "SNOOZEHIRE_BIND_IP": "10.89.1.10",
        "SNOOZEHIRE_SUPERVISOR_EXTRA_ENV": "A_ONE, B_TWO",
    }
    config = config_from_env(env)
    assert config.token == SUPERVISOR_TOKEN
    assert (config.host, config.port, config.max_runs) == ("10.89.1.10", 7070, 2)
    assert config.claude_command == ("/usr/local/bin/claude",)
    assert config.extra_env_keys == {"A_ONE", "B_TWO"}
    with pytest.raises(SystemExit, match="SNOOZEHIRE_RUNS_DIR"):
        config_from_env({k: v for k, v in env.items() if k != "SNOOZEHIRE_RUNS_DIR"})
    token_file.write_text("short\n", encoding="utf-8")
    with pytest.raises(SystemExit, match="too short"):
        config_from_env(env)


def test_supervisor_is_standard_library_only(tmp_path: Path) -> None:
    """The worker image runs this one file with the system Python (no engine package)."""
    path = Path(sup_module.__file__)
    tree = ast.parse(path.read_text(encoding="utf-8"))
    roots: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            roots.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            assert node.level == 0, "no relative imports"
            roots.add((node.module or "").split(".")[0])
    assert roots <= set(sys.stdlib_module_names) | {"__future__"}
    # Isolated, without site-packages (so the installed engine is not importable), from
    # an empty directory: it starts and asks for its configuration.
    result = subprocess.run(  # noqa: S603 - a fixed argv
        [sys.executable, "-I", "-S", str(path)],
        capture_output=True,
        text=True,
        timeout=60,
        env={"PATH": os.environ.get("PATH", "")},
        cwd=tmp_path,
        check=False,
    )
    assert result.returncode != 0
    assert "missing environment variable SNOOZEHIRE_MEMBER_ID" in result.stderr


# --------------------------------------------------------------------------- HTTP


@dataclass
class Live:
    supervisor: Supervisor
    client: httpx.AsyncClient
    dirs: RunDirs

    @property
    def auth(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {SUPERVISOR_TOKEN}"}

    async def run(self, body: Body) -> httpx.Response:
        return await self.client.post("/v1/runs", json=body, headers=self.auth)


async def _start(dirs: RunDirs, config: SupervisorConfig) -> AsyncIterator[Live]:
    supervisor = Supervisor(config)
    host, port = await supervisor.start()
    async with httpx.AsyncClient(
        base_url=f"http://{host}:{port}", timeout=60, trust_env=False
    ) as client:
        try:
            yield Live(supervisor, client, dirs)
        finally:
            await supervisor.close()


@pytest.fixture
async def live(dirs: RunDirs) -> AsyncIterator[Live]:
    async for item in _start(dirs, _config(dirs.runs)):
        yield item


@pytest.fixture
async def live_one(dirs: RunDirs) -> AsyncIterator[Live]:
    async for item in _start(dirs, replace(_config(dirs.runs), max_runs=1)):
        yield item


async def _wait_until(condition: Callable[[], bool], timeout_s: float = 15) -> None:
    deadline = time.monotonic() + timeout_s
    while not condition():
        if time.monotonic() > deadline:
            msg = "condition not reached"
            raise AssertionError(msg)
        await asyncio.sleep(0.02)


def _sleeping(dirs: RunDirs, run_id: str, seconds: int = 30, timeout_s: float = 60) -> Body:
    return run_body(dirs, run_id=run_id, stdin=f"SLEEP {seconds}", timeout_s=timeout_s)


async def test_healthz_needs_no_token_and_reveals_nothing(live: Live) -> None:
    response = await live.client.get("/healthz")
    assert response.status_code == 200
    assert response.json() == {"ok": True, "member_id": "asha", "running": 0}
    assert (await live.client.post("/healthz")).status_code == 405


@pytest.mark.parametrize(
    "headers",
    [
        {},
        {"Authorization": "Bearer wrong-token"},
        {"Authorization": f"Basic {SUPERVISOR_TOKEN}"},
        {"Authorization": "Bearer"},
        {"Authorization": f"Bearer {SUPERVISOR_TOKEN}x"},
    ],
)
async def test_every_v1_call_needs_the_member_token(live: Live, headers: dict[str, str]) -> None:
    for path in ("/v1/runs", "/v1/runs/cancel-all", "/v1/runs/r1/cancel", "/v1/nope"):
        response = await live.client.post(path, json=run_body(live.dirs), headers=headers)
        assert response.status_code == 401, path
    assert live.supervisor.running == 0


async def test_routing_errors(live: Live) -> None:
    assert (await live.client.get("/v1/runs", headers=live.auth)).status_code == 405
    assert (await live.client.post("/v1/other", headers=live.auth)).status_code == 404
    assert (await live.client.get("/")).status_code == 404


async def _raw(live: Live, request: bytes) -> bytes:
    host, port = live.supervisor.address
    reader, writer = await asyncio.open_connection(host, port)
    writer.write(request)
    await writer.drain()
    reply = await reader.read()
    writer.close()
    return reply


async def test_garbage_on_the_socket_gets_a_400(live: Live) -> None:
    assert (await _raw(live, b"HELLO\r\n\r\n")).startswith(b"HTTP/1.1 400 ")
    bad_length = b"POST /v1/runs HTTP/1.1\r\nContent-Length: -1\r\n\r\n"
    assert (await _raw(live, bad_length)).startswith(b"HTTP/1.1 400 ")


async def test_an_oversized_body_is_refused_before_it_is_read(live: Live) -> None:
    head = f"POST /v1/runs HTTP/1.1\r\nContent-Length: {(8 << 20) + 1}\r\n\r\n"
    assert (await _raw(live, head.encode())).startswith(b"HTTP/1.1 413 ")


async def test_a_run_gets_a_clean_child_and_the_token_is_redacted(
    live: Live, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG, logger="snoozehire.supervisor")
    response = await live.run(run_body(live.dirs))
    assert response.status_code == 200
    assert CLAUDE_TOKEN not in response.text  # SEC1: neither stdout nor stderr leaks it
    assert CLAUDE_TOKEN not in caplog.text
    reply = cast("dict[str, object]", response.json())
    assert reply["returncode"] == 0
    assert reply["timed_out"] is False
    assert reply["cancelled"] is False
    assert "[redacted]" in str(reply["stderr"])
    child = cast("dict[str, object]", json.loads(str(reply["stdout"])))
    assert child["result"] == "token=[redacted]"
    assert child["args"] == cast("list[str]", run_body(live.dirs)["argv"])[1:]
    assert _same_dir(str(child["cwd"]), live.dirs.work)
    assert child["home"] == str(live.dirs.home)
    assert child["path"] == _config(live.dirs.runs).child_path
    assert child["prompt_len"] == len("Apply to job 1.")
    expected = {
        "PATH",
        "LANG",
        "DISABLE_AUTOUPDATER",
        "DISABLE_TELEMETRY",
        "DISABLE_ERROR_REPORTING",
        "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC",
        "HOME",
        "USERPROFILE",
        "CLAUDE_CONFIG_DIR",
        "CLAUDE_CODE_OAUTH_TOKEN",
    }
    os_added = {"__CF_USER_TEXT_ENCODING", "SYSTEMROOT", "LC_CTYPE"}
    keys = set(cast("list[str]", child["env_keys"]))
    assert expected <= keys
    assert keys - expected <= os_added


async def test_a_refused_run_answers_400_and_starts_nothing(live: Live) -> None:
    body = _env_with(live.dirs, LD_PRELOAD="/tmp/evil.so")
    response = await live.run(body)
    assert response.status_code == 400
    assert response.json() == {"error": "environment variable LD_PRELOAD is not allowed"}
    assert CLAUDE_TOKEN not in response.text


async def test_a_run_past_its_timeout_is_killed(live: Live) -> None:
    started = time.monotonic()
    response = await live.run(_sleeping(live.dirs, "slow", seconds=30, timeout_s=1))
    reply = cast("dict[str, object]", response.json())
    assert reply["timed_out"] is True
    assert reply["returncode"] != 0
    assert time.monotonic() - started < 20
    assert live.supervisor.running == 0


async def test_cancel_all_kills_every_run(live: Live) -> None:
    first = asyncio.create_task(live.run(_sleeping(live.dirs, "one")))
    second = asyncio.create_task(live.run(_sleeping(live.dirs, "two")))
    await _wait_until(lambda: live.supervisor.running == 2)
    response = await live.client.post("/v1/runs/cancel-all", headers=live.auth)
    assert response.json() == {"cancelled": 2}
    for task in (first, second):
        reply = cast("dict[str, object]", (await task).json())
        assert reply["cancelled"] is True
        assert reply["returncode"] != 0
    assert live.supervisor.running == 0


async def test_cancel_one_run(live: Live) -> None:
    task = asyncio.create_task(live.run(_sleeping(live.dirs, "target")))
    await _wait_until(lambda: live.supervisor.running == 1)
    other = await live.client.post("/v1/runs/missing/cancel", headers=live.auth)
    assert other.json() == {"cancelled": False}
    hit = await live.client.post("/v1/runs/target/cancel", headers=live.auth)
    assert hit.json() == {"cancelled": True}
    assert cast("dict[str, object]", (await task).json())["cancelled"] is True


async def test_a_busy_worker_answers_429(live_one: Live) -> None:
    task = asyncio.create_task(live_one.run(_sleeping(live_one.dirs, "busy")))
    await _wait_until(lambda: live_one.supervisor.running == 1)
    response = await live_one.run(run_body(live_one.dirs, run_id="next"))
    assert response.status_code == 429
    await live_one.client.post("/v1/runs/cancel-all", headers=live_one.auth)
    await task


async def test_a_duplicate_run_id_answers_409(live: Live) -> None:
    task = asyncio.create_task(live.run(_sleeping(live.dirs, "same")))
    await _wait_until(lambda: live.supervisor.running == 1)
    response = await live.run(run_body(live.dirs, run_id="same"))
    assert response.status_code == 409
    await live.client.post("/v1/runs/cancel-all", headers=live.auth)
    await task


async def test_close_kills_running_runs(dirs: RunDirs) -> None:
    supervisor = Supervisor(_config(dirs.runs))
    host, port = await supervisor.start()
    async with httpx.AsyncClient(base_url=f"http://{host}:{port}", trust_env=False) as client:
        task = asyncio.create_task(
            client.post(
                "/v1/runs",
                json=_sleeping(dirs, "closing"),
                headers={"Authorization": f"Bearer {SUPERVISOR_TOKEN}"},
                timeout=60,
            )
        )
        await _wait_until(lambda: supervisor.running == 1)
        await supervisor.close()
        reply = cast("dict[str, object]", (await task).json())
    assert reply["cancelled"] is True
