"""``snoozehire server``: install, update and run the self-hosted team server (TM1, TM8,
H10, X7, ADR-0011).

* ``install`` / ``update`` / ``rollback`` / ``backup`` / ``restore`` / ``export-keys``
* ``member add | remove | list``
* ``render`` (regenerate compose files) and ``tailscale`` (serve / funnel commands)
* ``keep-awake`` (laptop run window), ``status-matrix`` (X7), ``hook pre-tool-use``
  (the plugin's defence-in-depth hook) and ``supervisor`` (the worker run supervisor)
"""

from __future__ import annotations

import sys
import time
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Annotated, NoReturn

import typer

from snoozehire.contracts._base import utc_now
from snoozehire.contracts.config import MemberRole
from snoozehire.contracts.errors import SnoozeHireError

from . import ops
from .compose import write_generated
from .disclaimer import DISCLAIMER
from .hooks import run_pre_tool_use
from .keepawake import acquire
from .preflight import funnel_command, serve_command
from .runner import CommandRunner, SubprocessRunner
from .state import ServerLayout
from .status_matrix import load_health, render_status_matrix

__all__ = ["app"]

app = typer.Typer(
    help="Self-hosted team server: install, update, members and backups (ADR-0011).",
    no_args_is_help=True,
)
member_app = typer.Typer(help="Add, remove and list team members (TM2, TM6).", no_args_is_help=True)
hook_app = typer.Typer(help="Claude Code plugin hooks (defence in depth).", no_args_is_help=True)
app.add_typer(member_app, name="member")
app.add_typer(hook_app, name="hook")

runner_factory: Callable[[], CommandRunner] = SubprocessRunner
"""Creates the command runner; tests replace it with a fake."""
clock: Callable[[], datetime] = utc_now
"""The current time; tests replace it."""

DEFAULT_DIR = Path.home() / "snoozehire-server"

Dir = Annotated[
    Path,
    typer.Option(
        "--dir", envvar="SNOOZEHIRE_SERVER_DIR", help="Install directory (no spaces in the path)."
    ),
]


def _fail(message: str, code: int = 1) -> NoReturn:
    typer.echo(f"error: {message}", err=True)
    raise typer.Exit(code)


def _layout(path: Path) -> ServerLayout:
    try:
        return ServerLayout(path.expanduser().absolute())
    except ValueError as exc:
        _fail(str(exc), 2)


def _report(report: ops.OpReport) -> None:
    for step in report.steps:
        typer.echo(f"  done: {step}")
    for warning in report.warnings:
        typer.echo(f"  note: {warning}")


def _guard[T](action: Callable[[], T]) -> T:
    try:
        return action()
    except (SnoozeHireError, FileNotFoundError, FileExistsError, ValueError) as exc:
        _fail(str(exc))


# --------------------------------------------------------------------------- install


@app.command()
def install(
    directory: Dir = DEFAULT_DIR,
    accept_terms: Annotated[
        bool, typer.Option("--accept-terms", help="Accept the responsible-use notice (L1).")
    ] = False,
    tailscale: Annotated[
        bool, typer.Option(help="Require Tailscale (the console is served only over it).")
    ] = True,
    configure_tailscale: Annotated[
        bool, typer.Option(help="Run `tailscale serve` (and funnel, if enabled) now.")
    ] = False,
    webhook_funnel: Annotated[
        bool, typer.Option(help="Expose only /webhooks/whatsapp publicly via Funnel (E6).")
    ] = False,
    start: Annotated[bool, typer.Option(help="Pull images and start the stack.")] = True,
    tag: Annotated[str | None, typer.Option(help="Image tag (default: this version).")] = None,
    registry: Annotated[
        str | None,
        typer.Option(
            envvar="SNOOZEHIRE_IMAGE_REGISTRY",
            help="Pull the images from this registry, e.g. localhost:5000 for images you "
            "built and pushed yourself (default: ghcr.io/ayush-devv). Kept for updates.",
        ),
    ] = None,
    network_base: Annotated[
        str, typer.Option(help="A free IPv4 /16 for the internal networks.")
    ] = "10.89.0.0/16",
    concurrency: Annotated[int, typer.Option(help="Jobs at once on the server (TM7).")] = 3,
) -> None:
    """Install the team server: check Docker and Tailscale, create keys, start (TM1)."""
    typer.echo(DISCLAIMER)
    if not accept_terms:
        if not sys.stdin.isatty():
            _fail("read the notice above and re-run with --accept-terms", 2)
        if not typer.confirm("Do you accept?", default=False):
            _fail("installation cancelled", 2)
    layout = _layout(directory)
    options = ops.InstallOptions(
        require_tailscale=tailscale,
        configure_tailscale=configure_tailscale,
        webhook_funnel=webhook_funnel,
        start=start,
        image_tag=tag,
        image_registry=registry,
        network_base=network_base,
        server_concurrency=concurrency,
    )
    report = _guard(lambda: ops.install(layout, options, runner_factory(), now=clock()))
    typer.echo(f"SnoozeHire server installed in {layout.root}")
    _report(report)
    typer.echo("Add members with: snoozehire server member add <id> --name <name> --login <email>")


@app.command()
def update(
    directory: Dir = DEFAULT_DIR,
    tag: Annotated[str | None, typer.Option(help="Image tag (default: this version).")] = None,
) -> None:
    """Pull pinned images, back up, migrate the database and restart (IN4)."""
    layout = _layout(directory)
    report = _guard(lambda: ops.update(layout, runner_factory(), now=clock(), tag=tag))
    typer.echo("updated")
    _report(report)


@app.command()
def rollback(
    directory: Dir = DEFAULT_DIR,
    archive: Annotated[
        Path | None, typer.Option(help="Backup to restore (default: the pre-update one).")
    ] = None,
    yes: Annotated[bool, typer.Option("--yes", help="Confirm replacing the current data.")] = False,
) -> None:
    """Restore the pre-update backup and the previous image digests."""
    if not yes:
        _fail("rollback replaces the current data with the backup; pass --yes", 2)
    layout = _layout(directory)
    report = _guard(lambda: ops.rollback(layout, runner_factory(), now=clock(), archive=archive))
    typer.echo("rolled back")
    _report(report)


@app.command()
def backup(
    directory: Dir = DEFAULT_DIR,
    online: Annotated[
        bool, typer.Option(help="Snapshot the database without stopping the stack.")
    ] = False,
    keep: Annotated[int, typer.Option(help="How many backups to keep.")] = 14,
) -> None:
    """Write an encrypted backup (keys, tokens and browser sessions are never included)."""
    layout = _layout(directory)
    report = _guard(
        lambda: ops.run_backup(layout, runner_factory(), now=clock(), online=online, keep=keep)
    )
    _report(report)


@app.command()
def restore(
    archive: Annotated[Path, typer.Argument(help="The .shbk backup to restore.")],
    directory: Dir = DEFAULT_DIR,
    yes: Annotated[bool, typer.Option("--yes", help="Confirm replacing the current data.")] = False,
) -> None:
    """Restore a backup (the current data is moved aside, never deleted)."""
    if not yes:
        _fail("restore replaces the current data; pass --yes", 2)
    layout = _layout(directory)
    report = _guard(lambda: ops.restore(layout, runner_factory(), archive, now=clock()))
    _report(report)


@app.command("export-keys")
def export_keys(
    target: Annotated[Path, typer.Argument(help="An empty folder outside the install.")],
    directory: Dir = DEFAULT_DIR,
) -> None:
    """Copy the key-encryption key and backup key for offline storage (ADR-0007)."""
    layout = _layout(directory)
    for path in _guard(lambda: ops.export_keys(layout, target)):
        typer.echo(f"copied {path}")
    typer.echo("Store these offline and separately from backups.")


@app.command()
def render(directory: Dir = DEFAULT_DIR) -> None:
    """Regenerate compose.yaml, .env, workers.json and server.yaml from server.json."""
    layout = _layout(directory)
    state = _guard(layout.load_state)
    for name in write_generated(layout, state):
        typer.echo(f"wrote {name}")


@app.command()
def status(directory: Dir = DEFAULT_DIR) -> None:
    """Show members, images and the last backup."""
    layout = _layout(directory)
    state = _guard(layout.load_state)
    typer.echo(f"install:  {layout.root}")
    typer.echo(f"hostname: {state.hostname or '(no Tailscale name)'}")
    typer.echo(f"engine:   {state.images.engine}")
    typer.echo(f"worker:   {state.images.worker}")
    typer.echo(f"backup:   {state.last_backup or 'none yet'}")
    for m in sorted(state.members, key=lambda m: m.index):
        flag = "" if m.active else " (inactive)"
        typer.echo(f"member:   {m.id} [{m.role.value}] {m.display_name}{flag}")


@app.command("tailscale")
def tailscale_commands(directory: Dir = DEFAULT_DIR) -> None:
    """Print the `tailscale serve` (console) and `funnel` (webhook only) commands."""
    layout = _layout(directory)
    state = _guard(layout.load_state)
    typer.echo(" ".join(serve_command(state)))
    if state.webhook_funnel:
        typer.echo(" ".join(funnel_command(state)))


# --------------------------------------------------------------------------- members


@member_app.command("add")
def member_add(
    member_id: Annotated[str, typer.Argument(help="Short id, e.g. asha.")],
    name: Annotated[str, typer.Option("--name", help="Display name.")],
    login: Annotated[
        str | None, typer.Option("--login", help="Their Tailscale login (console sign-in).")
    ] = None,
    admin: Annotated[bool, typer.Option("--admin", help="Give the admin role (TM6).")] = False,
    start: Annotated[bool, typer.Option(help="Start the worker now.")] = True,
    directory: Dir = DEFAULT_DIR,
) -> None:
    """Add a member: their own worker, volume, network and token (TM2, TM9)."""
    layout = _layout(directory)
    role = MemberRole.ADMIN if admin else MemberRole.MEMBER
    report = _guard(
        lambda: ops.add_member(
            layout,
            runner_factory(),
            member_id=member_id,
            display_name=name,
            role=role,
            tailscale_login=login,
            start=start,
            now=clock(),
        )
    )
    typer.echo(f"added {member_id}")
    _report(report)


@member_app.command("remove")
def member_remove(
    member_id: Annotated[str, typer.Argument(help="The member to remove.")],
    purge: Annotated[bool, typer.Option("--purge", help="Also delete all their data.")] = False,
    yes: Annotated[bool, typer.Option("--yes", help="Confirm --purge.")] = False,
    directory: Dir = DEFAULT_DIR,
) -> None:
    """Remove a member's worker and revoke its token (data is kept unless --purge)."""
    if purge and not yes:
        _fail("--purge permanently deletes the member's data; pass --yes", 2)
    layout = _layout(directory)
    report = _guard(
        lambda: ops.remove_member(
            layout, runner_factory(), member_id=member_id, purge=purge, now=clock()
        )
    )
    typer.echo(f"removed {member_id}")
    _report(report)


@member_app.command("list")
def member_list(directory: Dir = DEFAULT_DIR) -> None:
    """List members (no secrets are shown)."""
    layout = _layout(directory)
    state = _guard(layout.load_state)
    for m in sorted(state.members, key=lambda m: m.index):
        login = m.tailscale_login or "-"
        typer.echo(f"{m.id}\t{m.role.value}\t{login}\t{m.display_name}")


# --------------------------------------------------------------------------- laptop and tools


@app.command("keep-awake")
def keep_awake_command(
    minutes: Annotated[int, typer.Option(help="How long to keep the machine awake.")] = 60,
) -> None:
    """Keep this laptop awake for a while, e.g. during a manual run (H10)."""
    hold = acquire("SnoozeHire manual run")
    if not hold.active:
        _fail(f"cannot keep the machine awake: {hold.detail}")
    typer.echo(f"keeping the machine awake for {minutes} min via {hold.method} (Ctrl-C stops)")
    try:
        time.sleep(max(minutes, 0) * 60)
    except KeyboardInterrupt:
        pass
    finally:
        hold.release()


@app.command("status-matrix")
def status_matrix(
    health: Annotated[
        Path | None, typer.Option(help="JSON list of adapter health records.")
    ] = None,
    output: Annotated[Path | None, typer.Option(help="Write here instead of stdout.")] = None,
) -> None:
    """Render the portal status matrix (X7) as Markdown."""
    records = _guard(lambda: load_health(health)) if health else []
    text = render_status_matrix(records, generated=None if health is None else clock().date())
    if output is None:
        typer.echo(text, nl=False)
    else:
        output.write_text(text, encoding="utf-8")
        typer.echo(f"wrote {output}")


@hook_app.command("pre-tool-use")
def hook_pre_tool_use() -> None:
    """Read a PreToolUse payload on stdin and deny unsafe calls (never fails the session)."""
    raise typer.Exit(run_pre_tool_use(sys.stdin, sys.stdout, sys.stderr))


@app.command()
def supervisor() -> None:
    """Run the worker's run supervisor (normally started by the worker image)."""
    from .supervisor import main

    main()
