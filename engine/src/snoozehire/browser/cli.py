"""``snoozehire browser ...`` commands (BF1, PV6, H8)."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated

import typer

from snoozehire.contracts.jobs import PortalKind

from .evidence import prune_evidence
from .posting import PostingStatus, check_posting_open

__all__ = ["app"]

app = typer.Typer(
    help="Browser tools: posting-open check and evidence retention.", no_args_is_help=True
)


@app.command("check-posting")
def check_posting(
    url: Annotated[str, typer.Argument(help="The job's apply or posting URL.")],
    portal: Annotated[PortalKind, typer.Option(help="Portal kind, for its closed signs.")] = (
        PortalKind.UNKNOWN
    ),
    live: Annotated[bool, typer.Option(help="Allow a request to a real (non-local) host.")] = False,
) -> None:
    """Check with one HTTP request whether a posting is still open (BF1)."""
    result = asyncio.run(check_posting_open(url, portal=portal, live=live))
    typer.echo(f"{result.status.value}: {result.reason}")
    if result.status is not PostingStatus.OPEN:
        raise typer.Exit(code=1)


@app.command("prune-evidence")
def prune(
    root: Annotated[Path, typer.Argument(help="The evidence root directory.")],
    days: Annotated[int, typer.Option(min=1, help="Keep step traces this many days (PV6).")] = 30,
) -> None:
    """Delete step traces older than the retention period; keep screenshots (PV6)."""
    removed = prune_evidence(root, trace_retention_days=days, now=datetime.now(UTC))
    typer.echo(f"removed {len(removed)} step trace(s)")
