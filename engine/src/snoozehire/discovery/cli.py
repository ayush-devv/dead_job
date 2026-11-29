"""``snoozehire discovery ...`` commands (A2, LOC2, ON10, H8).

Offline helpers that need no accounts:

* ``pages``: the suggested result pages per search for a daily cap (A2).
* ``locate``: how a location string is understood, aliases and regions expanded (LOC2).
* ``history``: preview a prior-applications file; ``--commit`` imports it into the
  member's store, so screening's cooldown and dedup never re-apply to those jobs (ON10,
  A8). Importing the same file again changes nothing.

Running discovery itself is scheduled by the spine; these commands never touch the
network.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Annotated

import typer

from snoozehire.config.runtime import Runtime
from snoozehire.contracts._base import utc_now
from snoozehire.contracts.config import CapsConfig, RunMode
from snoozehire.screening.locations import LocationResolver
from snoozehire.store.db import Database
from snoozehire.store.migrations import upgrade
from snoozehire.store.opportunities import SqlOpportunityStore

from .history_import import (
    ImportReport,
    PriorApplication,
    import_prior_history,
    parse_history_csv,
    parse_history_text,
)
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


async def _import(url: str, member: str, records: list[PriorApplication]) -> ImportReport:
    db = Database.open(url)
    try:
        await upgrade(db)
        return await import_prior_history(SqlOpportunityStore(db), member, records, now=utc_now())
    finally:
        await db.dispose()


@app.command("history")
def history_command(
    path: Annotated[
        Path, typer.Argument(exists=True, dir_okay=False, readable=True, help="CSV or text file.")
    ],
    commit: Annotated[
        bool,
        typer.Option("--commit", help="Store the applications (without it nothing is stored)."),
    ] = False,
    member: Annotated[str, typer.Option("--member", "-m", help="Member ID.")] = "local",
    data_dir: Annotated[
        Path | None,
        typer.Option("--data-dir", envvar="SNOOZEHIRE_DATA_DIR", help="SnoozeHire data directory."),
    ] = None,
    mode: Annotated[RunMode, typer.Option("--mode", help="laptop or server layout.")] = (
        RunMode.LAPTOP
    ),
) -> None:
    """Preview a prior-applications file (ON10); ``--commit`` imports it for the member so
    the agent never re-applies to those jobs (A8)."""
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
    if not commit:
        typer.echo("preview only: nothing is stored (pass --commit to import)")
        return
    runtime = Runtime.create(data_dir, mode)
    report = asyncio.run(_import(runtime.database_url(), member, result.records))
    typer.echo(
        f"imported for {member}: {report.created} new, {report.merged} updated, "
        f"{report.unchanged} unchanged"
    )
