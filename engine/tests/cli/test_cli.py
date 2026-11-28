"""Tests for the root CLI: --version and module command discovery (H8, IN1)."""

from __future__ import annotations

import importlib
import sys
import textwrap
from collections.abc import Iterator
from pathlib import Path
from types import ModuleType

import pytest
import typer
from typer.testing import CliRunner

import snoozehire
from snoozehire.cli import (
    CliDiscoveryError,
    app,
    discover_command_groups,
    get_app,
    register_command_groups,
)

runner = CliRunner()


def test_version() -> None:
    result = runner.invoke(app, ["--version"])
    assert result.exit_code == 0
    assert result.output.strip() == f"snoozehire {snoozehire.__version__}"


def test_no_args_shows_help() -> None:
    result = runner.invoke(get_app(), [])
    assert "Usage" in result.output


def test_real_package_discovery_is_clean() -> None:
    # Every module CLI that exists must load (strict), so CI catches a broken one.
    groups = discover_command_groups(strict=True)
    assert all(isinstance(g.app, typer.Typer) for g in groups)


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(textwrap.dedent(text), encoding="utf-8")


@pytest.fixture
def fake_pkg(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[ModuleType]:
    """A throwaway package tree shaped like ``snoozehire`` with module CLIs."""
    root = tmp_path / "fakepkg_cli"
    _write(root / "__init__.py", "")
    _write(root / "alpha" / "__init__.py", "")
    _write(
        root / "alpha" / "cli.py",
        """
        import typer
        app = typer.Typer()

        @app.command()
        def hello() -> None:
            print("hello from alpha")
        """,
    )
    _write(root / "beta" / "__init__.py", "")
    _write(
        root / "beta" / "cli.py",
        """
        import typer
        COMMAND_NAME = None
        app = typer.Typer()

        @app.command()
        def doctor() -> None:
            print("doctor ran")

        @app.command()
        def status() -> None:
            print("status ran")
        """,
    )
    _write(root / "gamma" / "__init__.py", "")  # no cli module: ignored
    _write(root / "broken" / "__init__.py", "")
    _write(root / "broken" / "cli.py", "raise RuntimeError('boom')\n")
    _write(root / "contracts" / "__init__.py", "")
    _write(root / "contracts" / "cli.py", "raise RuntimeError('contracts are never scanned')\n")
    monkeypatch.syspath_prepend(str(tmp_path))  # pyright: ignore[reportUnknownMemberType]
    module = importlib.import_module("fakepkg_cli")
    yield module
    for name in [n for n in sys.modules if n == "fakepkg_cli" or n.startswith("fakepkg_cli.")]:
        del sys.modules[name]


def test_discovery_registers_groups_and_merges_top_level(
    fake_pkg: ModuleType, capsys: pytest.CaptureFixture[str]
) -> None:
    groups = discover_command_groups(fake_pkg, strict=False)
    assert [(g.package, g.name) for g in groups] == [("alpha", "alpha"), ("beta", None)]
    assert "skipping commands from fakepkg_cli.broken.cli" in capsys.readouterr().err

    root = typer.Typer()

    @root.callback()
    def _cb() -> None:  # pyright: ignore[reportUnusedFunction]
        """Root."""

    register_command_groups(root, groups)
    assert "hello from alpha" in runner.invoke(root, ["alpha", "hello"]).output
    assert "doctor ran" in runner.invoke(root, ["doctor"]).output
    assert "status ran" in runner.invoke(root, ["status"]).output


def test_strict_mode_raises_on_broken_cli(fake_pkg: ModuleType) -> None:
    with pytest.raises(CliDiscoveryError, match="broken"):
        discover_command_groups(fake_pkg, strict=True)


def test_strict_mode_from_environment(
    fake_pkg: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SNOOZEHIRE_STRICT_CLI", "1")
    with pytest.raises(CliDiscoveryError):
        discover_command_groups(fake_pkg)


def test_duplicate_group_names_are_an_error(fake_pkg: ModuleType) -> None:
    groups = discover_command_groups(fake_pkg, strict=False)
    alpha = next(g for g in groups if g.name == "alpha")
    with pytest.raises(CliDiscoveryError, match="claimed by both"):
        register_command_groups(typer.Typer(), [alpha, alpha])
