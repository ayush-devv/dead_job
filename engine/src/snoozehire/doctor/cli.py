"""``snoozehire doctor``: the ON7 health check, as a top-level command (H8).

``COMMAND_NAME = None`` merges it into the root (``snoozehire doctor``, not a group).
Everything heavy is imported inside the command, so the other commands (and the
plugin's PreToolUse hook) stay fast.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Annotated

import typer

from snoozehire.contracts.config import RunMode

__all__ = ["COMMAND_NAME", "app"]

COMMAND_NAME = None

app = typer.Typer(help="Health checks (ON7).")


@app.command("doctor")
def doctor(
    member: Annotated[
        str, typer.Option("--member", "-m", help="The member to check (laptop: local).")
    ] = "local",
    data_dir: Annotated[
        Path | None,
        typer.Option("--data-dir", envvar="SNOOZEHIRE_DATA_DIR", help="SnoozeHire data directory."),
    ] = None,
    mode: Annotated[RunMode, typer.Option("--mode", help="laptop or server layout.")] = (
        RunMode.LAPTOP
    ),
    as_json: Annotated[bool, typer.Option("--json", help="Print the results as JSON.")] = False,
    install_browsers: Annotated[
        bool,
        typer.Option(
            "--install-browsers", help="First download Playwright's Chromium (laptop setup)."
        ),
    ] = False,
) -> None:
    """Check config, database, mail, Claude token, caps, browser, PDF toolchain, adapters.

    Exits 1 when any check fails; warnings (a pause, no TeX engine) still exit 0."""
    import asyncio

    from snoozehire.config.paths import default_data_dir

    from . import checks

    if install_browsers:
        code = checks.install_chromium()
        if code != 0:
            typer.echo("Installing Chromium failed; see the output above.", err=True)
            raise typer.Exit(code)
    root = (data_dir or default_data_dir()).expanduser()
    results = asyncio.run(checks.diagnose(root, mode, member))
    if as_json:
        typer.echo(json.dumps([r.to_json() for r in results], indent=2))
    else:
        for line in checks.render_text(results):
            typer.echo(line)
    raise typer.Exit(checks.exit_code(results))
