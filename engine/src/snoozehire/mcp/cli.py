"""``snoozehire mcp``: inspect the engine tools (ADR-0003, ADR-0007).

Importing this module has no side effects: no server starts and no token is issued.
The tool server itself runs inside the engine process, started by the spine.
"""

from __future__ import annotations

import json
from typing import Annotated

import typer

from snoozehire.contracts.tools import TOOL_SPECS, ToolName

__all__ = ["app"]

app = typer.Typer(help="Inspect the engine MCP tools that model runs can be granted.")


@app.command("tools")
def list_tools(
    as_json: Annotated[
        bool, typer.Option("--json", help="Print input/output JSON schemas.")
    ] = False,
) -> None:
    """List every engine tool with its side effect and whether it needs a browser."""
    if as_json:
        payload = {
            name.value: {
                "description": spec.description,
                "side_effect": spec.side_effect.value if spec.side_effect else None,
                "needs_browser": spec.needs_browser,
                "input_schema": spec.input_model.model_json_schema(),
                "output_schema": spec.output_model.model_json_schema(),
            }
            for name, spec in TOOL_SPECS.items()
        }
        typer.echo(json.dumps(payload, indent=2))
        return
    for name in sorted(TOOL_SPECS, key=lambda n: n.value):
        spec = TOOL_SPECS[name]
        effect = spec.side_effect.value if spec.side_effect else "-"
        browser = "browser" if spec.needs_browser else "-"
        typer.echo(f"{name.value:<20} {effect:<20} {browser:<8} {spec.description}")


@app.command("schema")
def tool_schema(name: Annotated[str, typer.Argument(help="Tool name, e.g. act.")]) -> None:
    """Print one tool's input JSON schema."""
    try:
        tool = ToolName(name)
    except ValueError:
        typer.echo(f"unknown tool {name!r}", err=True)
        raise typer.Exit(code=2) from None
    typer.echo(json.dumps(TOOL_SPECS[tool].input_model.model_json_schema(), indent=2))
