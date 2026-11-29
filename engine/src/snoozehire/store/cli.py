"""``snoozehire store ...``: migrate (with a backup first), back up, export and delete
a member's data (IN4, PV4), and prune third-party data past its retention (PV3)."""

from __future__ import annotations

import asyncio
import json
from datetime import datetime
from pathlib import Path
from typing import Annotated

import typer

from snoozehire.config.paths import sent_log_path
from snoozehire.config.runtime import Runtime
from snoozehire.contracts._base import utc_now
from snoozehire.contracts.config import RunMode
from snoozehire.contracts.errors import ConfigError
from snoozehire.mail.sent_log import JsonlSentLog

from .audit import SqlAuditSink
from .db import Database
from .export import delete_member_data, export_member_data
from .migrations import backup_sqlite, upgrade
from .retention import PruneReport, prune_third_party_data

__all__ = ["app"]

app = typer.Typer(help="Database migrations, backups, export, delete and prune (IN4, PV3, PV4).")

DataDir = Annotated[
    Path | None,
    typer.Option("--data-dir", envvar="SNOOZEHIRE_DATA_DIR", help="SnoozeHire data directory."),
]
Mode = Annotated[RunMode, typer.Option("--mode", help="laptop or server layout.")]
Member = Annotated[str, typer.Option("--member", "-m", help="Member ID.")]


def _runtime(data_dir: Path | None, mode: RunMode) -> Runtime:
    return Runtime.create(data_dir, mode)


async def _migrate(url: str) -> str:
    db = Database.open(url)
    try:
        result = await upgrade(db)
    finally:
        await db.dispose()
    if result.before == result.after:
        return f"already at revision {result.after}"
    note = f"; backup: {result.backup}" if result.backup else ""
    return f"migrated {result.before or 'empty'} -> {result.after}{note}"


@app.command()
def migrate(data_dir: DataDir = None, mode: Mode = RunMode.LAPTOP) -> None:
    """Upgrade the database schema, backing it up first when it holds data (IN4)."""
    runtime = _runtime(data_dir, mode)
    typer.echo(asyncio.run(_migrate(runtime.database_url())))


@app.command()
def backup(
    destination: Annotated[Path | None, typer.Argument(help="Backup file to write.")] = None,
    data_dir: DataDir = None,
    mode: Mode = RunMode.LAPTOP,
) -> None:
    """Online backup of the SQLite database (safe while SnoozeHire runs)."""
    runtime = _runtime(data_dir, mode)
    db = Database.open(runtime.database_url())
    path = db.sqlite_path
    asyncio.run(db.dispose())
    if path is None or not path.exists():
        typer.echo(
            "error: backup supports SQLite databases only (use pg_dump for Postgres)", err=True
        )
        raise typer.Exit(code=1)
    target = destination or path.parent / "backups" / f"{path.stem}-{utc_now():%Y%m%dT%H%M%SZ}.db"
    typer.echo(f"wrote {backup_sqlite(path, target)}")


async def _export(url: str, member: str) -> dict[str, list[dict[str, object]]]:
    db = Database.open(url)
    try:
        await upgrade(db)
        return await export_member_data(db, member)
    finally:
        await db.dispose()


@app.command()
def export(
    output: Annotated[Path, typer.Argument(help="JSON file to write.")],
    member: Member = "local",
    data_dir: DataDir = None,
    mode: Mode = RunMode.LAPTOP,
) -> None:
    """Export every database row of one member as JSON (PV4). Secrets are not exported."""
    runtime = _runtime(data_dir, mode)
    data = asyncio.run(_export(runtime.database_url(), member))
    output.write_text(json.dumps(data, indent=2, sort_keys=True), encoding="utf-8")
    typer.echo(f"wrote {sum(len(v) for v in data.values())} rows to {output}")


async def _delete(url: str, member: str) -> dict[str, int]:
    db = Database.open(url)
    try:
        await upgrade(db)
        return await delete_member_data(db, member)
    finally:
        await db.dispose()


@app.command()
def delete(
    member: Member = "local",
    data_dir: DataDir = None,
    mode: Mode = RunMode.LAPTOP,
    yes: Annotated[bool, typer.Option("--yes", help="Confirm the permanent deletion.")] = False,
) -> None:
    """Permanently delete every database row of one member, secrets included (PV4)."""
    if not yes:
        typer.echo("error: this permanently deletes the member's data; pass --yes", err=True)
        raise typer.Exit(code=1)
    runtime = _runtime(data_dir, mode)
    counts = asyncio.run(_delete(runtime.database_url(), member))
    typer.echo(f"deleted {sum(counts.values())} rows of member {member!r}")


async def _prune(url: str, member: str, days: int, now: datetime) -> PruneReport:
    db = Database.open(url)
    try:
        await upgrade(db)
        return await prune_third_party_data(
            db, member, retention_days=days, now=now, audit=SqlAuditSink(db)
        )
    finally:
        await db.dispose()


@app.command()
def prune(
    member: Member = "local",
    days: Annotated[
        int | None,
        typer.Option(min=1, help="Override privacy.third_party_retention_days for this run."),
    ] = None,
    data_dir: DataDir = None,
    mode: Mode = RunMode.LAPTOP,
) -> None:
    """Delete recruiter contacts, outreach messages and inbox events older than the
    member's retention limit (PV3). Opt-outs are kept. The engine also does this daily."""
    runtime = _runtime(data_dir, mode)
    try:
        retention = days or runtime.config(member).privacy.third_party_retention_days
    except ConfigError as exc:
        typer.echo(f"error: {exc.message}; pass --days to prune without a config", err=True)
        raise typer.Exit(code=1) from exc
    report = asyncio.run(_prune(runtime.database_url(), member, retention, utc_now()))
    log = JsonlSentLog(sent_log_path(runtime.data_dir, member))
    records = asyncio.run(log.prune(report.cutoff))
    typer.echo(
        f"pruned {report.total} rows and {records} sent-log records of member {member!r} "
        f"older than {retention} day(s)"
    )
