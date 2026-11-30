"""``snoozehire mcp``: inspect the engine tools, and serve the conductor's read-only
tools over stdio (ADR-0003, ADR-0007, ADR-0011).

Importing this module has no side effects: no server starts and no token is issued.

* ``tools`` / ``schema`` describe the engine tools that model runs can be granted. That
  tool server runs inside the engine process (streamable HTTP, per-job tokens), started
  by the spine.
* ``serve`` is the Claude Code plugin's MCP server (``.mcp.json``): read-only status and
  parked jobs for the interactive conductor, which has no job token
  (:mod:`snoozehire.mcp.conductor`).
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Annotated

import typer

from snoozehire.contracts.config import RunMode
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


@app.command("serve")
def serve(
    member: Annotated[
        str, typer.Option("--member", "-m", help="The member whose status is served.")
    ] = "local",
    data_dir: Annotated[
        Path | None,
        typer.Option("--data-dir", envvar="SNOOZEHIRE_DATA_DIR", help="SnoozeHire data directory."),
    ] = None,
    mode: Annotated[RunMode, typer.Option("--mode", help="laptop or server layout.")] = (
        RunMode.LAPTOP
    ),
) -> None:
    """Serve the conductor's read-only tools over stdio (the plugin's MCP server).

    stdout carries only the MCP protocol; logs go to stderr."""
    import asyncio
    import logging
    import os
    import sys

    from snoozehire.config.runtime import DATABASE_URL_ENV, Runtime

    from .conductor import ConductorTools, database_for, serve_stdio

    logging.basicConfig(stream=sys.stderr, level=logging.WARNING)
    runtime = Runtime.create(data_dir, mode)
    override = bool(os.environ.get(DATABASE_URL_ENV))
    db = database_for(runtime.data_dir, runtime.database_url(), override=override)

    async def main() -> None:
        try:
            await serve_stdio(ConductorTools(db, runtime.configs, member))
        finally:
            if db is not None:
                await db.dispose()

    asyncio.run(main())
