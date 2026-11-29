"""The plugin's defence-in-depth hook (S3, S5, SEC1, X6) and laptop keep-awake (H10)."""

from __future__ import annotations

import io
import json
import subprocess
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, time
from pathlib import Path

import pytest

from snoozehire.contracts.config import RunWindow
from snoozehire.server.hooks import evaluate_pre_tool_use, protected_data_dirs, run_pre_tool_use
from snoozehire.server.keepawake import (
    ES_CONTINUOUS,
    ES_SYSTEM_REQUIRED,
    KeepAwake,
    KeepAwakeController,
    ProcessHandle,
    acquire,
    keep_awake,
    keep_awake_command,
)

# --------------------------------------------------------------------------- hook


@pytest.fixture
def data_dir(tmp_path: Path) -> Path:
    path = tmp_path / "SnoozeHire-data"
    path.mkdir()
    return path


@pytest.fixture
def plugin_root(tmp_path: Path) -> Path:
    path = tmp_path / "plugins" / "snoozehire"
    path.mkdir(parents=True)
    return path


def _decide(
    tool: str, tool_input: dict[str, object], data_dir: Path, plugin_root: Path, cwd: Path
) -> tuple[bool, str]:
    payload: dict[str, object] = {
        "hook_event_name": "PreToolUse",
        "tool_name": tool,
        "tool_input": tool_input,
        "cwd": str(cwd),
    }
    decision = evaluate_pre_tool_use(payload, data_dirs=[data_dir], plugin_root=plugin_root)
    return decision.allow, decision.reason


@pytest.mark.parametrize(
    ("command", "reason"),
    [
        ("claude --dangerously-skip-permissions -p hi", "permission bypass"),
        ("claude --permission-mode bypassPermissions", "permission bypass"),
        ("security find-generic-password -s snoozehire -w", "typed by the engine"),
        ("secret-tool lookup service snoozehire", "typed by the engine"),
        ("keyring get snoozehire claude/token", "typed by the engine"),
        ("sqlite3 ~/.local/share/snoozehire/snoozehire.db 'select *'", "database directly"),
        ('tar czf /tmp/x.tgz "$SNOOZEHIRE_DATA_DIR"', "managed by the engine"),
    ],
)
def test_bash_denials(
    command: str, reason: str, data_dir: Path, plugin_root: Path, tmp_path: Path
) -> None:
    allow, why = _decide("Bash", {"command": command}, data_dir, plugin_root, tmp_path)
    assert not allow
    assert reason in why


def test_bash_touching_the_data_dir_is_denied(
    data_dir: Path, plugin_root: Path, tmp_path: Path
) -> None:
    allow, _ = _decide(
        "Bash", {"command": f"cat {data_dir}/x.json"}, data_dir, plugin_root, tmp_path
    )
    assert not allow


@pytest.mark.parametrize(
    "command",
    [
        "git status",
        "uv run pytest",
        "snoozehire policy status",
        "security find-generic-password -s github",  # not SnoozeHire's secret
        "sqlite3 other.db .tables",
    ],
)
def test_unrelated_bash_is_allowed(
    command: str, data_dir: Path, plugin_root: Path, tmp_path: Path
) -> None:
    assert _decide("Bash", {"command": command}, data_dir, plugin_root, tmp_path)[0]


def test_file_tools_cannot_reach_the_data_dir(
    data_dir: Path, plugin_root: Path, tmp_path: Path
) -> None:
    for tool, key in (
        ("Read", "file_path"),
        ("Grep", "path"),
        ("Glob", "path"),
        ("Write", "file_path"),
    ):
        allow, why = _decide(
            tool, {key: str(data_dir / "members")}, data_dir, plugin_root, tmp_path
        )
        assert not allow, tool
        assert "snoozehire commands" in why
    relative = data_dir.name + "/snoozehire.db"
    assert not _decide("Read", {"file_path": relative}, data_dir, plugin_root, data_dir.parent)[0]
    sneaky = str(tmp_path / "x" / ".." / data_dir.name / "db")
    assert not _decide("Read", {"file_path": sneaky}, data_dir, plugin_root, tmp_path)[0]


def test_plugin_files_can_be_read_but_never_edited(
    data_dir: Path, plugin_root: Path, tmp_path: Path
) -> None:
    skill = str(plugin_root / "skills" / "conductor" / "SKILL.md")
    assert _decide("Read", {"file_path": skill}, data_dir, plugin_root, tmp_path)[0]
    for tool in ("Edit", "Write", "MultiEdit"):
        allow, why = _decide(tool, {"file_path": skill}, data_dir, plugin_root, tmp_path)
        assert not allow
        assert "reviewed diffs" in why


def test_unrelated_tools_and_odd_payloads_are_allowed(
    data_dir: Path, plugin_root: Path, tmp_path: Path
) -> None:
    assert _decide("WebSearch", {"query": "x"}, data_dir, plugin_root, tmp_path)[0]
    assert _decide("Read", {"file_path": str(tmp_path / "a.txt")}, data_dir, plugin_root, tmp_path)[
        0
    ]
    assert evaluate_pre_tool_use({"tool_name": "Bash"}, data_dirs=[data_dir]).allow
    assert evaluate_pre_tool_use({"tool_input": {}}, data_dirs=[data_dir]).allow
    assert evaluate_pre_tool_use(
        {"tool_name": "Bash", "tool_input": {"command": 5}}, data_dirs=[data_dir]
    ).allow


def _hook(stdin: str, env: dict[str, str]) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    code = run_pre_tool_use(io.StringIO(stdin), out, err, env)
    return code, out.getvalue(), err.getvalue()


def test_hook_io_denies_with_the_documented_shape(data_dir: Path, plugin_root: Path) -> None:
    env = {"SNOOZEHIRE_DATA_DIR": str(data_dir), "CLAUDE_PLUGIN_ROOT": str(plugin_root)}
    payload = {"tool_name": "Read", "tool_input": {"file_path": str(data_dir / "x")}}
    code, out, _ = _hook(json.dumps(payload), env)
    assert code == 0
    decision = json.loads(out)["hookSpecificOutput"]
    assert decision["hookEventName"] == "PreToolUse"
    assert decision["permissionDecision"] == "deny"
    assert decision["permissionDecisionReason"].startswith("SnoozeHire guard:")


@pytest.mark.parametrize("stdin", ["", "not json", "[1, 2]", '"text"'])
def test_hook_io_fails_open_on_malformed_input(stdin: str) -> None:
    code, out, _ = _hook(stdin, {})
    assert code == 0
    assert out == ""


def test_protected_dirs_include_the_override(tmp_path: Path) -> None:
    dirs = protected_data_dirs({"SNOOZEHIRE_DATA_DIR": str(tmp_path)})
    assert tmp_path in dirs
    assert any(d.name.lower() == "snoozehire" for d in dirs)


# --------------------------------------------------------------------------- keep-awake


def test_keep_awake_commands_per_platform() -> None:
    assert keep_awake_command("darwin", pid=42, reason="r") == [
        "caffeinate",
        "-i",
        "-m",
        "-s",
        "-w",
        "42",
    ]
    linux = keep_awake_command("linux", pid=42, reason="x" * 500)
    assert linux is not None
    assert linux[0] == "systemd-inhibit"
    assert "--what=idle:sleep" in linux
    assert "--mode=block" in linux
    assert max(len(a) for a in linux) < 200
    assert keep_awake_command("win32", pid=42, reason="r") is None
    assert keep_awake_command("freebsd14", pid=42, reason="r") is None


@dataclass
class FakeProcess:
    running: bool = True
    terminated: int = 0

    def poll(self) -> int | None:
        return None if self.running else 0

    def terminate(self) -> None:
        self.terminated += 1
        self.running = False

    def wait(self, timeout: float | None = None) -> int:
        del timeout
        return 0


@dataclass
class Launcher:
    launched: list[list[str]] = field(default_factory=list[list[str]])
    process: FakeProcess = field(default_factory=FakeProcess)

    def __call__(self, argv: Sequence[str]) -> ProcessHandle:
        self.launched.append(list(argv))
        return self.process


@pytest.mark.parametrize("platform", ["darwin", "linux"])
def test_acquire_and_release_with_a_helper_process(platform: str) -> None:
    launcher = Launcher()
    with keep_awake("run", platform=platform, launcher=launcher, which=lambda n: f"/bin/{n}") as h:
        assert h.active
        assert launcher.launched[0][0] in {"caffeinate", "systemd-inhibit"}
    assert not h.active
    assert launcher.process.terminated == 1
    h.release()  # idempotent
    assert launcher.process.terminated == 1


def test_missing_helper_or_platform_is_reported_not_raised() -> None:
    launcher = Launcher()
    missing = acquire("run", platform="linux", launcher=launcher, which=lambda _: None)
    assert not missing.active
    assert "not installed" in missing.detail
    assert launcher.launched == []
    other = acquire("run", platform="aix", launcher=launcher)
    assert not other.active

    def broken(argv: Sequence[str]) -> ProcessHandle:
        raise OSError("exec format error")

    failed = acquire("run", platform="darwin", launcher=broken, which=lambda n: n)
    assert not failed.active
    assert "could not start" in failed.detail


def test_windows_execution_state() -> None:
    calls: list[int] = []

    def setter(flags: int) -> int:
        calls.append(flags)
        return 1

    hold = acquire("run", platform="win32", setter=setter)
    assert hold.active
    assert calls == [ES_CONTINUOUS | ES_SYSTEM_REQUIRED]
    hold.release()
    assert calls[-1] == ES_CONTINUOUS
    assert not acquire("run", platform="win32", setter=lambda _: 0).active


@pytest.mark.skipif(
    __import__("sys").platform == "win32", reason="checks the non-Windows error path"
)
def test_windows_setter_is_unavailable_elsewhere() -> None:
    hold = acquire("run", platform="win32")
    assert not hold.active
    assert "unavailable" in hold.detail


def test_controller_holds_only_inside_an_overnight_window() -> None:
    holds: list[KeepAwake] = []

    def acquirer(reason: str) -> KeepAwake:
        hold = KeepAwake("fake", True, reason, _process=FakeProcess())
        holds.append(hold)
        return hold

    window = RunWindow(start=time(22, 0), end=time(6, 0), timezone="UTC")
    controller = KeepAwakeController(acquirer)
    assert controller.update(window, datetime(2026, 11, 30, 21, 59, tzinfo=UTC)) is False
    assert controller.update(window, datetime(2026, 11, 30, 23, 0, tzinfo=UTC)) is True
    assert controller.update(window, datetime(2026, 12, 1, 2, 0, tzinfo=UTC)) is True
    assert len(holds) == 1  # one hold across midnight, not one per tick
    assert controller.update(window, datetime(2026, 12, 1, 6, 0, tzinfo=UTC)) is False
    assert not holds[0].active
    no_awake = window.model_copy(update={"keep_awake": False})
    assert controller.update(no_awake, datetime(2026, 12, 1, 23, 0, tzinfo=UTC)) is False
    assert controller.update(None, datetime(2026, 12, 1, 23, 0, tzinfo=UTC)) is False
    controller.update(window, datetime(2026, 12, 1, 23, 0, tzinfo=UTC))
    controller.close()
    assert not controller.holding
    assert all(not h.active for h in holds)


def test_real_launcher_is_never_used_in_tests(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(*_: object, **__: object) -> object:
        msg = "tests must not start real keep-awake helpers"
        raise AssertionError(msg)

    monkeypatch.setattr(subprocess, "Popen", refuse)
    hold = acquire("run", platform="darwin", launcher=Launcher(), which=lambda n: n)
    assert hold.active
    hold.release()
