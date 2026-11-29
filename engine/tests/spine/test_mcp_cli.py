"""``snoozehire mcp`` commands are discoverable and side-effect free."""

from __future__ import annotations

import json

from typer.testing import CliRunner

from snoozehire.cli import discover_command_groups
from snoozehire.mcp.cli import app


def test_mcp_group_is_discovered() -> None:
    names = {g.name for g in discover_command_groups(strict=True)}
    assert "mcp" in names


def test_tools_lists_every_tool() -> None:
    result = CliRunner().invoke(app, ["tools"])
    assert result.exit_code == 0
    assert "submit_application" in result.output
    assert "send_email" in result.output


def test_tools_json_has_schemas() -> None:
    result = CliRunner().invoke(app, ["tools", "--json"])
    assert result.exit_code == 0
    payload = json.loads(result.output)
    assert payload["act"]["needs_browser"] is True
    assert payload["submit_application"]["side_effect"] == "submit_application"
    assert payload["act"]["input_schema"]["additionalProperties"] is False


def test_schema_of_unknown_tool_fails() -> None:
    result = CliRunner().invoke(app, ["schema", "bash"])
    assert result.exit_code == 2
    ok = CliRunner().invoke(app, ["schema", "observe"])
    assert ok.exit_code == 0
    assert json.loads(ok.output)["title"] == "ObserveInput"
