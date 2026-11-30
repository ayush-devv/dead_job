"""``snoozehire store ...``: migrate (with a backup first), back up, export and delete
a member's data (IN4, PV4), and prune third-party data past its retention (PV3).

``export`` writes one zip: ``database.json`` (every row of the member, secret *names*
only) and ``files/`` (profile, fact bank, Q&A bank, resumes, JD snapshots, provenance,
attempts, proposals, the sent log, evidence and, on a laptop, ``config.yaml``).
``delete`` removes all of that, the browser profile and run directories, and every
secret of the member, in the OS keychain too (see :mod:`snoozehire.store.member_files`
and :mod:`snoozehire.vault.erase`)."""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import zipfile
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Annotated

import typer
from sqlalchemy import select

from snoozehire.config.paths import sent_log_path
from snoozehire.config.runtime import Runtime
from snoozehire.contracts._base import utc_now
from snoozehire.contracts.config import RunMode, SnoozeHireConfig
from snoozehire.contracts.connectors import SERVER_SECRETS_OWNER
from snoozehire.contracts.errors import ConfigError, SecretUnavailable
from snoozehire.mail.sent_log import JsonlSentLog
from snoozehire.spine.history import purge_member_workflows
from snoozehire.vault.erase import delete_member_secrets, member_secret_refs
from snoozehire.vault.keyring_store import KeyringSecretStore, keyring_available

from .audit import SqlAuditSink
from .db import Database, sync_url
from .export import delete_member_data, export_member_data, member_tables
from .member_files import (
    MemberFiles,
    delete_member_files,
    export_member_files,
    locate_member_files,
)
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
UseKeyring = Annotated[
    bool | None,
    typer.Option("--keyring/--no-keyring", help="Force the OS keychain on or off (laptop)."),
]

RUNS_DIR_ENV = "SNOOZEHIRE_RUNS_DIR"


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


def _refuse_server_owner(member: str) -> None:
    if member == SERVER_SECRETS_OWNER:
        typer.echo(f"error: {member!r} holds the server's own secrets, not a member's", err=True)
        raise typer.Exit(code=2)


def _config(runtime: Runtime, member: str) -> SnoozeHireConfig | None:
    try:
        return runtime.config(member)
    except ConfigError:
        return None


def _keyring_store(mode: RunMode, use_keyring: bool | None) -> KeyringSecretStore | None:
    """The OS keychain store when this installation keeps secrets there (laptop with a
    keychain); otherwise secrets live in the encrypted ``secrets`` table."""
    if use_keyring is None:
        use_keyring = mode is RunMode.LAPTOP and keyring_available()
    return KeyringSecretStore() if use_keyring else None


async def _known_members(db: Database) -> set[str]:
    """Every member ID with a row in the database."""
    found: set[str] = set()
    async with db.session() as session:
        for table in member_tables():
            rows = await session.execute(select(table.c.member_id).distinct())
            found.update(str(m) for m in rows.scalars() if m)
    return found


def _member_files(
    runtime: Runtime, member: str, others: set[str], config: SnoozeHireConfig | None
) -> MemberFiles:
    runs = os.environ.get(RUNS_DIR_ENV)
    return locate_member_files(
        runtime.data_dir,
        member,
        mode=runtime.mode,
        runs_dir=Path(runs) if runs else None,
        other_members=others,
        owns_config=config is not None and config.member_id == member,
    )


@dataclass(slots=True)
class _Export:
    data: dict[str, list[dict[str, object]]]
    others: set[str] = field(default_factory=set[str])


async def _export(runtime: Runtime, member: str, use_keyring: bool | None) -> _Export:
    db = Database.open(runtime.database_url())
    try:
        await upgrade(db)
        data = await export_member_data(db, member)
        others = await _known_members(db) - {member}
    finally:
        await db.dispose()
    names = {str(row["name"]) for row in data.get("secret_names", [])}
    keychain = _keyring_store(runtime.mode, use_keyring)
    if keychain is not None:
        names.update(await keychain.names(member))
    data["secret_names"] = [{"name": n} for n in sorted(names)]
    return _Export(data=data, others=others)


@app.command()
def export(
    output: Annotated[Path, typer.Argument(help="The zip file to write (.zip is added).")],
    member: Member = "local",
    data_dir: DataDir = None,
    mode: Mode = RunMode.LAPTOP,
    keyring_flag: UseKeyring = None,
) -> None:
    """Export all of one member's data as one zip (PV4): every database row as
    ``database.json`` and the member's files (profile, Q&A bank, resumes, evidence...)
    under ``files/``. Secret values are never exported, only their names; the browser
    profile (cookies) is not exported."""
    _refuse_server_owner(member)
    runtime = _runtime(data_dir, mode)
    target = output if output.suffix.lower() == ".zip" else output.with_suffix(".zip")
    result = asyncio.run(_export(runtime, member, keyring_flag))
    files = _member_files(runtime, member, result.others, _config(runtime, member))
    with zipfile.ZipFile(target, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("database.json", json.dumps(result.data, indent=2, sort_keys=True))
        count = export_member_files(files, archive)
    with contextlib.suppress(OSError):
        target.chmod(0o600)  # personal data: the owner only (POSIX)
    rows = sum(len(v) for v in result.data.values())
    typer.echo(f"wrote {rows} rows and {count} files of member {member!r} to {target}")


@dataclass(slots=True)
class _Deleted:
    rows: dict[str, int]
    secrets: list[str]
    others: set[str]


async def _delete(
    runtime: Runtime, member: str, use_keyring: bool | None, config: SnoozeHireConfig | None
) -> _Deleted:
    """Secrets first (their names come partly from rows), then every row."""
    db = Database.open(runtime.database_url())
    try:
        await upgrade(db)
        secrets: list[str] = []
        keychain = _keyring_store(runtime.mode, use_keyring)
        if keychain is not None:
            refs = await member_secret_refs(db, member, keychain, config=config)
            secrets = await delete_member_secrets(keychain, refs)
        others = await _known_members(db) - {member}
        rows = await delete_member_data(db, member)
    finally:
        await db.dispose()
    return _Deleted(rows=rows, secrets=secrets, others=others)


@app.command()
def delete(
    member: Member = "local",
    data_dir: DataDir = None,
    mode: Mode = RunMode.LAPTOP,
    yes: Annotated[bool, typer.Option("--yes", help="Confirm the permanent deletion.")] = False,
    keyring_flag: UseKeyring = None,
) -> None:
    """Permanently delete all of one member's data (PV4): every database row, the
    durable workflow history (inputs and step outputs of their runs), every secret (the
    encrypted vault rows, or the OS keychain items on a laptop), the member's files and
    evidence, the browser profile (sign-ins) and run directories, and on a laptop the
    settings file (``config.yaml``; setup starts fresh). On the team server the
    member's ``config.yaml`` is kept for the admin's ``server member remove``. Stop the
    member's runs first (``policy kill``)."""
    _refuse_server_owner(member)
    if not yes:
        typer.echo("error: this permanently deletes the member's data; pass --yes", err=True)
        raise typer.Exit(code=1)
    runtime = _runtime(data_dir, mode)
    config = _config(runtime, member)
    try:
        result = asyncio.run(_delete(runtime, member, keyring_flag, config))
    except SecretUnavailable as exc:
        typer.echo(f"error: {exc.message}; nothing was deleted, try again", err=True)
        raise typer.Exit(code=1) from exc
    failed = False
    try:
        workflows = purge_member_workflows(sync_url(runtime.database_url()), member)
    except Exception as exc:  # the rest is still deleted; the user retries this part
        typer.echo(f"error: could not delete the workflow history ({type(exc).__name__})", err=True)
        workflows, failed = 0, True
    files = _member_files(runtime, member, result.others, config)
    removed = delete_member_files(files)
    typer.echo(
        f"deleted {sum(result.rows.values())} rows, {workflows} workflow run(s), "
        f"{len(result.secrets)} keychain secret(s) and {len(removed)} file location(s) "
        f"of member {member!r}"
    )
    for path in files.kept:
        if not path.exists():
            continue
        if runtime.mode is RunMode.SERVER:
            typer.echo(f"kept {path} (the admin removes it with: server member remove --purge)")
        else:
            typer.echo(f"kept {path}: it does not load as {member!r}'s settings")
    for path in files.shared:
        if path.exists():
            typer.echo(f"skipped {path}: another member's ID maps to it too")
    if failed:
        raise typer.Exit(code=1)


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
