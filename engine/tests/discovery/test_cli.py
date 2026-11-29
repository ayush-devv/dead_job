"""``snoozehire discovery`` commands (A2, LOC2, ON10)."""

from __future__ import annotations

from pathlib import Path

from typer.testing import CliRunner

from snoozehire.cli import discover_command_groups
from snoozehire.discovery.cli import app
from tests.discovery.helpers import FIXTURES

runner = CliRunner()


def test_group_is_discovered_in_strict_mode() -> None:
    names = {g.name for g in discover_command_groups(strict=True)}
    assert "discovery" in names


def test_pages() -> None:
    result = runner.invoke(app, ["pages", "--cap", "25", "--searches", "1"])
    assert result.exit_code == 0
    assert "5 page(s) per search" in result.output


def test_locate() -> None:
    result = runner.invoke(app, ["locate", "Gurgaon, Haryana"])
    assert result.exit_code == 0
    assert "Gurugram | Haryana | IN" in result.output
    remote = runner.invoke(app, ["locate", "India (Remote)"])
    assert "remote" in remote.output
    unknown = runner.invoke(app, ["locate", "   "])
    assert unknown.exit_code == 1


def test_history_preview_csv_and_text() -> None:
    csv_result = runner.invoke(
        app, ["history", str(FIXTURES / "history" / "prior_applications.csv")]
    )
    assert csv_result.exit_code == 0
    assert (
        "Acme Careers Testbed | Backend Engineer II | 2026-10-01 | submitted" in csv_result.output
    )
    assert "3 application(s), 3 problem(s)" in csv_result.output
    text_result = runner.invoke(app, ["history", str(FIXTURES / "history" / "prior_list.txt")])
    assert text_result.exit_code == 0
    assert "4 application(s)" in text_result.output


def test_history_with_only_problems_fails(tmp_path: Path) -> None:
    bad = tmp_path / "bad.txt"
    bad.write_text("nothing useful here\n", encoding="utf-8")
    result = runner.invoke(app, ["history", str(bad)])
    assert result.exit_code == 1
