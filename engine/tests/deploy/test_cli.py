"""``snoozehire server ...`` end to end through Typer, with a fake command runner
(TM1, TM2, IN4, L1, H10, ADR-0011). Nothing touches Docker or Tailscale."""

from __future__ import annotations

from pathlib import Path

import pytest
import typer
from typer.testing import CliRunner

from snoozehire.cli import CommandGroup, register_command_groups
from snoozehire.server import cli
from snoozehire.server.keepawake import KeepAwake
from snoozehire.server.state import ServerLayout
from tests.deploy.helpers import NOW, FakeRunner


@pytest.fixture
def fake(monkeypatch: pytest.MonkeyPatch) -> FakeRunner:
    runner = FakeRunner()
    monkeypatch.setattr(cli, "runner_factory", lambda: runner)
    monkeypatch.setattr(cli, "clock", lambda: NOW)
    return runner


@pytest.fixture
def root(tmp_path: Path) -> Path:
    return tmp_path / "srv"


def _cli(*args: str, input_text: str | None = None) -> tuple[int, str]:
    result = CliRunner().invoke(cli.app, list(args), input=input_text)
    return result.exit_code, result.output


def _installed(root: Path) -> None:
    code, out = _cli("install", "--accept-terms", "--dir", str(root))
    assert code == 0, out


def test_the_group_registers_under_the_root_cli() -> None:
    root_app = typer.Typer()

    @root_app.callback()
    def _root() -> None:  # pyright: ignore[reportUnusedFunction] - registered by decorator
        """Root."""

    register_command_groups(root_app, [CommandGroup("server", "server", cli.app)])
    result = CliRunner().invoke(root_app, ["server", "--help"])
    assert result.exit_code == 0
    for command in ("install", "update", "rollback", "backup", "restore", "member", "keep-awake"):
        assert command in result.output


@pytest.mark.usefixtures("fake")
def test_install_requires_accepting_the_notice(root: Path) -> None:
    code, out = _cli("install", "--dir", str(root))
    assert code == 2
    assert "LinkedIn" in out  # the L1 notice is shown first
    assert "--accept-terms" in out
    assert not root.exists()


@pytest.mark.usefixtures("fake")
def test_install_refuses_a_path_with_spaces(tmp_path: Path) -> None:
    code, out = _cli("install", "--accept-terms", "--dir", str(tmp_path / "has space"))
    assert code == 2
    assert "error:" in out


def test_install_members_status_and_tailscale(root: Path, fake: FakeRunner) -> None:
    _installed(root)
    assert fake.ran("up --detach")
    code, out = _cli(
        "member", "add", "asha", "--name", "Asha Test", "--login", "asha.test@example.com",
        "--dir", str(root),
    )  # fmt: skip
    assert code == 0, out
    assert "added asha" in out
    code, out = _cli("member", "add", "ops", "--name", "Team Admin", "--admin", "--dir", str(root))
    assert code == 0, out
    code, out = _cli("member", "list", "--dir", str(root))
    assert out.splitlines() == [
        "asha\tmember\tasha.test@example.com\tAsha Test",
        "ops\tadmin\t-\tTeam Admin",
    ]
    code, out = _cli("status", "--dir", str(root))
    assert "member:   asha [member] Asha Test" in out
    assert "backup:   none yet" in out
    code, out = _cli("tailscale", "--dir", str(root))
    assert out.startswith("tailscale serve")
    code, out = _cli("render", "--dir", str(root))
    assert "wrote compose.yaml" in out


@pytest.mark.usefixtures("fake")
def test_dangerous_commands_need_yes(root: Path) -> None:
    _installed(root)
    _cli("member", "add", "asha", "--name", "Asha Test", "--dir", str(root))
    code, out = _cli("member", "remove", "asha", "--purge", "--dir", str(root))
    assert code == 2
    assert "--yes" in out
    assert ServerLayout(root).worker_home("asha").exists()
    code, out = _cli("restore", str(root / "backups" / "x.shbk"), "--dir", str(root))
    assert code == 2
    code, out = _cli("rollback", "--dir", str(root))
    assert code == 2
    code, out = _cli("member", "remove", "asha", "--dir", str(root))
    assert code == 0, out


def test_backup_update_and_errors(root: Path, fake: FakeRunner) -> None:
    _installed(root)
    code, out = _cli("backup", "--dir", str(root))
    assert code == 0, out
    assert "snoozehire-20261129T230000Z.shbk" in out
    code, out = _cli("rollback", "--yes", "--dir", str(root))
    assert code == 1
    assert "no update backup" in out
    fake.fail("docker pull")
    code, out = _cli("update", "--tag", "0.2.0", "--dir", str(root))
    assert code == 1
    assert out.startswith("error:")
    code, out = _cli("status", "--dir", str(root.parent / "nowhere"))
    assert code == 1


@pytest.mark.usefixtures("fake")
def test_export_keys(root: Path, tmp_path: Path) -> None:
    _installed(root)
    code, out = _cli("export-keys", str(tmp_path / "usb"), "--dir", str(root))
    assert code == 0, out
    assert "kek.key" in out
    assert "offline" in out
    code, out = _cli("export-keys", str(root / "inside"), "--dir", str(root))
    assert code == 1


def test_keep_awake_reports_failure_and_releases(monkeypatch: pytest.MonkeyPatch) -> None:
    def unavailable(reason: str) -> KeepAwake:
        return KeepAwake("none", False, f"no helper for {reason}")

    monkeypatch.setattr(cli, "acquire", unavailable)
    code, out = _cli("keep-awake", "--minutes", "0")
    assert code == 1
    assert "no helper" in out
    held: list[KeepAwake] = []

    def active(reason: str) -> KeepAwake:
        hold = KeepAwake("caffeinate", True, reason)
        held.append(hold)
        return hold

    monkeypatch.setattr(cli, "acquire", active)
    code, out = _cli("keep-awake", "--minutes", "0")
    assert code == 0
    assert "via caffeinate" in out
    assert not held[0].active  # released on exit
