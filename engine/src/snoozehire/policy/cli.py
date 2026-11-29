"""``snoozehire policy ...``: the kill switch, pauses and today's budgets (H7, S1, T4).

``snoozehire policy kill`` is the one command that stops every module immediately: the
switch lives in the database, so running jobs in every process see it before their
next side effect.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Annotated

import typer

from snoozehire.config.runtime import Runtime
from snoozehire.contracts.config import RunMode
from snoozehire.contracts.policy import ModuleName, PauseReason
from snoozehire.store.audit import SqlAuditSink
from snoozehire.store.db import Database
from snoozehire.store.migrations import upgrade

from .killswitch import SqlKillSwitch
from .service import SqlPolicyService

__all__ = ["app"]

app = typer.Typer(help="Kill switch, pauses and budgets (H7, S1, T4).")

DataDir = Annotated[
    Path | None,
    typer.Option("--data-dir", envvar="SNOOZEHIRE_DATA_DIR", help="SnoozeHire data directory."),
]
Mode = Annotated[RunMode, typer.Option("--mode", help="laptop or server layout.")]
OptionalMember = Annotated[
    str | None, typer.Option("--member", "-m", help="One member (default: everyone).")
]
Member = Annotated[str, typer.Option("--member", "-m", help="Member ID.")]
ModuleArg = Annotated[
    str, typer.Argument(help="apply, discovery, collector, outreach, monitor, inbox or all.")
]


def _module(value: str) -> ModuleName | None:
    if value.strip().lower() == "all":
        return None
    try:
        return ModuleName(value.strip().lower())
    except ValueError:
        choices = ", ".join(m.value for m in ModuleName)
        typer.echo(f"error: unknown module {value!r}; use one of {choices} or all", err=True)
        raise typer.Exit(code=2) from None


def _run[T](runtime: Runtime, work: Callable[[Database], Awaitable[T]]) -> T:
    async def main() -> T:
        db = Database.open(runtime.database_url())
        try:
            await upgrade(db)
            return await work(db)
        finally:
            await db.dispose()

    return asyncio.run(main())


@app.command()
def kill(
    reason: Annotated[str, typer.Option("--reason", "-r", help="Why (audited).")] = "manual stop",
    member: OptionalMember = None,
    data_dir: DataDir = None,
    mode: Mode = RunMode.LAPTOP,
) -> None:
    """Engage the kill switch: every module stops before its next side effect (H7)."""

    async def work(db: Database) -> None:
        switch = SqlKillSwitch(db, audit=SqlAuditSink(db))
        await switch.engage(member_id=member, reason=reason, actor="cli")

    _run(Runtime.create(data_dir, mode), work)
    typer.echo(f"kill switch ENGAGED for {member or 'every member'}: {reason}")


@app.command()
def release(
    member: OptionalMember = None, data_dir: DataDir = None, mode: Mode = RunMode.LAPTOP
) -> None:
    """Release the kill switch at the same scope."""

    async def work(db: Database) -> None:
        await SqlKillSwitch(db, audit=SqlAuditSink(db)).release(member_id=member, actor="cli")

    _run(Runtime.create(data_dir, mode), work)
    typer.echo(f"kill switch released for {member or 'every member'}")


@app.command()
def pause(
    module: ModuleArg,
    member: Member = "local",
    reason: Annotated[str, typer.Option("--reason", "-r", help="Detail (audited).")] = "",
    data_dir: DataDir = None,
    mode: Mode = RunMode.LAPTOP,
) -> None:
    """Pause one module (or all) for a member."""
    target = _module(module)
    runtime = Runtime.create(data_dir, mode)

    async def work(db: Database) -> None:
        policy = SqlPolicyService(db, runtime.configs)
        await policy.pause(member, target, PauseReason.MANUAL, reason, actor="cli")

    _run(runtime, work)
    typer.echo(f"paused {module} for {member}")


@app.command()
def resume(
    module: ModuleArg,
    member: Member = "local",
    data_dir: DataDir = None,
    mode: Mode = RunMode.LAPTOP,
) -> None:
    """Lift a pause; ``all`` lifts every pause of the member, automatic ones included."""
    target = _module(module)
    runtime = Runtime.create(data_dir, mode)

    async def work(db: Database) -> None:
        policy = SqlPolicyService(db, runtime.configs)
        if target is None:
            await policy.resume_everything(member)
        else:
            await policy.resume(member, target)

    _run(runtime, work)
    typer.echo(f"resumed {module} for {member}")


@app.command()
def status(member: Member = "local", data_dir: DataDir = None, mode: Mode = RunMode.LAPTOP) -> None:
    """Show the kill switch, pauses and today's budget use."""
    runtime = Runtime.create(data_dir, mode)

    async def work(db: Database) -> list[str]:
        policy = SqlPolicyService(db, runtime.configs)
        lines: list[str] = []
        engaged = await policy.kill_switch.is_engaged(member)
        lines.append(f"kill switch: {'ENGAGED' if engaged else 'off'}")
        pauses = await policy.pauses(member)
        if pauses:
            lines.extend(f"paused: {m} ({r.value})" for m, r in sorted(pauses.items()))
        else:
            lines.append("paused: nothing")
        for item in await policy.budget_status(member):
            limit = "unlimited" if item.limit is None else f"{item.limit:g}"
            subject = f" [{item.subject}]" if item.subject else ""
            lines.append(f"{item.kind.value}{subject}: {item.used:g} / {limit}")
        return lines

    for line in _run(runtime, work):
        typer.echo(line)
