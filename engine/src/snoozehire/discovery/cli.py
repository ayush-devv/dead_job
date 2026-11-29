"""``snoozehire discovery ...`` commands (A2, LOC2, ON10, H8).

Offline helpers that need no accounts:

* ``pages``: the suggested result pages per search for a daily cap (A2).
* ``locate``: how a location string is understood, aliases and regions expanded (LOC2).
* ``history``: preview a prior-applications file before importing it (ON10).

Running discovery itself is scheduled by the spine; these commands never touch the
network.
"""

from __future__ import annotations

from pathlib import Path
from typing import Annotated

import typer

from snoozehire.contracts.config import CapsConfig
from snoozehire.screening.locations import LocationResolver

from .history_import import parse_history_csv, parse_history_text
from .pages import suggest_pages

__all__ = ["app"]

app = typer.Typer(
    name="discovery",
    help="Job discovery helpers: page suggestions, locations, prior history.",
    no_args_is_help=True,
)


@app.command("pages")
def pages_command(
    cap: Annotated[int, typer.Option(min=0, max=200, help="Applications per day.")] = 25,
    searches: Annotated[int, typer.Option(min=1, help="Enabled saved searches.")] = 1,
) -> None:
    """Suggest result pages per search from the daily cap (A2)."""
    caps = CapsConfig(applications_per_day=cap)
    typer.echo(f"{suggest_pages(caps, searches=searches)} page(s) per search")


@app.command("locate")
def locate_command(
    text: Annotated[str, typer.Argument(help="A location, e.g. 'Gurgaon, Haryana'.")],
) -> None:
    """Show how a location is read: canonical city, region, country, remote (LOC2)."""
    found = LocationResolver().parse(text)
    if not found:
        typer.echo("not understood")
        raise typer.Exit(code=1)
    for loc in found:
        parts = [loc.city or "-", loc.region or "-", loc.country or "-"]
        typer.echo(" | ".join(parts) + (" | remote" if loc.remote else ""))


@app.command("history")
def history_command(
    path: Annotated[
        Path, typer.Argument(exists=True, dir_okay=False, readable=True, help="CSV or text file.")
    ],
) -> None:
    """Preview a prior-applications file (ON10); nothing is stored."""
    text = path.read_text(encoding="utf-8")
    result = parse_history_csv(text) if path.suffix.lower() == ".csv" else parse_history_text(text)
    for record in result.records:
        when = record.applied_on.isoformat() if record.applied_on else "date unknown"
        typer.echo(f"{record.company} | {record.title} | {when} | {record.status.value}")
    for error in result.errors:
        typer.echo(f"skipped: {error}", err=True)
    typer.echo(f"{len(result.records)} application(s), {len(result.errors)} problem(s)")
    if result.errors and not result.records:
        raise typer.Exit(code=1)
