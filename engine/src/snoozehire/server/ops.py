"""Team-server operations: install, members, update, backup, restore, rollback (TM1, TM2,
TM9, IN4, SEC1, SEC4, ADR-0011).

Every external command goes through a :class:`~.runner.CommandRunner`, so the whole
flow is tested without Docker. The engine never needs the Docker socket: these
operations run from the admin's shell on the server.
"""

from __future__ import annotations

import os
import shutil
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from snoozehire.contracts.config import MemberRole, SnoozeHireConfig
from snoozehire.contracts.errors import SnoozeHireError

from . import backup as backups
from .compose import ENGINE_DATA_DIR, ENGINE_SERVICE, dump_yaml, worker_service, write_generated
from .images import default_images, resolve_digest
from .keys import (
    create_key_file,
    create_text_secret,
    ensure_private_dir,
    load_key_file,
    new_supervisor_token,
    new_vnc_password,
)
from .preflight import (
    CheckResult,
    funnel_command,
    run_preflight,
    serve_command,
    tailscale_hostname,
)
from .runner import CommandFailed, CommandResult, CommandRunner
from .state import (
    DEFAULT_IMAGE_REGISTRY,
    ImageSet,
    MemberRecord,
    ServerLayout,
    ServerState,
    validate_member_id,
    validate_registry,
)

__all__ = [
    "InstallOptions",
    "OpReport",
    "PreflightFailed",
    "ServerOpError",
    "add_member",
    "compose_argv",
    "export_keys",
    "install",
    "remove_member",
    "restore",
    "rollback",
    "run_backup",
    "update",
]


class ServerOpError(SnoozeHireError):
    """A server operation could not complete; the message says what to do next."""

    code = "server_op_failed"


class PreflightFailed(ServerOpError):
    """Docker, compose or Tailscale is missing or not ready."""

    code = "preflight_failed"

    def __init__(self, checks: Sequence[CheckResult]) -> None:
        failed = [c for c in checks if not c.ok]
        lines = [f"{c.name}: {c.detail}. {c.hint}".strip() for c in failed]
        super().__init__("pre-install checks failed:\n  " + "\n  ".join(lines))
        self.checks = list(checks)


@dataclass
class OpReport:
    """What an operation did, in order, plus warnings for the admin."""

    steps: list[str] = field(default_factory=list[str])
    warnings: list[str] = field(default_factory=list[str])
    backup: Path | None = None

    def step(self, text: str) -> None:
        """Record a finished step."""
        self.steps.append(text)

    def warn(self, text: str) -> None:
        """Record something the admin must know or do."""
        self.warnings.append(text)


@dataclass(frozen=True, slots=True)
class InstallOptions:
    """Choices for ``snoozehire server install``."""

    require_tailscale: bool = True
    configure_tailscale: bool = False
    webhook_funnel: bool = False
    start: bool = True
    image_tag: str | None = None
    image_registry: str | None = None
    network_base: str = "10.89.0.0/16"
    server_concurrency: int = 3
    uid: int | None = None
    gid: int | None = None


# --------------------------------------------------------------------------- helpers


def compose_argv(layout: ServerLayout, *args: str) -> list[str]:
    """``docker compose`` bound to this install's files."""
    return [
        "docker",
        "compose",
        "--project-directory",
        str(layout.root),
        "--file",
        str(layout.compose_file),
        "--env-file",
        str(layout.env_file),
        *args,
    ]


def _compose(
    runner: CommandRunner,
    layout: ServerLayout,
    *args: str,
    what: str,
    env: Mapping[str, str] | None = None,
    timeout_s: float = 900,
) -> CommandResult:
    result = runner.run(compose_argv(layout, *args), cwd=layout.root, env=env, timeout_s=timeout_s)
    if not result.ok:
        raise CommandFailed(result, what)
    return result


def _ids() -> tuple[int, int]:
    if sys.platform == "win32":
        return 1000, 1000
    return os.getuid(), os.getgid()


def _make_dirs(layout: ServerLayout) -> None:
    for path in (layout.data_dir, layout.backups_dir, layout.root / "workers", layout.runs_dir):
        ensure_private_dir(path)
    ensure_private_dir(layout.kek_file.parent)
    ensure_private_dir(layout.worker_secrets_dir)


def _pin_images(runner: CommandRunner, images: ImageSet) -> ImageSet:
    return ImageSet(
        engine=resolve_digest(runner, images.engine), worker=resolve_digest(runner, images.worker)
    )


def _pull(runner: CommandRunner, images: ImageSet) -> None:
    for ref in (images.engine, images.worker):
        result = runner.run(["docker", "pull", ref], timeout_s=1800)
        if not result.ok:
            raise CommandFailed(result, f"pull {ref}")


# --------------------------------------------------------------------------- install


def install(
    layout: ServerLayout, options: InstallOptions, runner: CommandRunner, *, now: datetime
) -> OpReport:
    """Check prerequisites, create keys and files, pull pinned images and start (TM1).

    Safe to re-run: existing keys, tokens and member data are never overwritten.
    """
    checks = run_preflight(runner, tailscale=options.require_tailscale)
    if not all(c.ok for c in checks):
        raise PreflightFailed(checks)
    report = OpReport(steps=[f"checked {c.name}: {c.detail}" for c in checks])
    uid, gid = _ids()
    registry = validate_registry(options.image_registry or DEFAULT_IMAGE_REGISTRY)
    if layout.exists():
        state = layout.load_state()
        state.webhook_funnel = state.webhook_funnel or options.webhook_funnel
        if options.image_registry:
            state.image_registry = registry  # the next update pulls from here
        report.step("found an existing install: keeping its keys, members and data")
    else:
        state = ServerState(
            created_at=now,
            uid=options.uid if options.uid is not None else uid,
            gid=options.gid if options.gid is not None else gid,
            network_base=options.network_base,
            server_concurrency=options.server_concurrency,
            webhook_funnel=options.webhook_funnel,
            images=default_images(options.image_tag, registry),
            image_registry=registry,
        )
    if options.require_tailscale:
        state.hostname = tailscale_hostname(runner) or state.hostname
    _make_dirs(layout)
    if layout.kek_file.exists():
        report.step("kept the existing key-encryption key")
    else:
        fingerprint = create_key_file(layout.kek_file)
        report.step(f"created the key-encryption key (id {fingerprint})")
        report.warn(
            "Back up the keys offline now: snoozehire server export-keys <usb-dir>. "
            "Without data/keys/kek.key, stored secrets can't be decrypted."
        )
    if not layout.backup_key_file.exists():
        create_key_file(layout.backup_key_file)
        report.step("created the backup encryption key")
    layout.save_state(state)
    report.step("wrote " + ", ".join(write_generated(layout, state)))
    if options.start:
        _start(layout, runner, state, report)
    else:
        report.warn("not started (--no-start); start with: snoozehire server update")
    _tailscale(layout, runner, state, options, report)
    return report


def _start(
    layout: ServerLayout, runner: CommandRunner, state: ServerState, report: OpReport
) -> None:
    if not state.images.pinned:
        _pull(runner, state.images)
        state.images = _pin_images(runner, state.images)
        layout.save_state(state)
        write_generated(layout, state)
        report.step(f"pinned images {state.images.engine} and {state.images.worker}")
    _compose(runner, layout, "up", "--detach", "--remove-orphans", what="compose up")
    report.step("started the engine and every member's worker")


def _tailscale(
    layout: ServerLayout,
    runner: CommandRunner,
    state: ServerState,
    options: InstallOptions,
    report: OpReport,
) -> None:
    commands = [serve_command(state)]
    if options.webhook_funnel:
        commands.append(funnel_command(state))
    if not options.require_tailscale:
        report.warn("Tailscale was not checked: the console is reachable only on 127.0.0.1")
        return
    if not options.configure_tailscale:
        for argv in commands:
            report.warn("to expose it, run: " + " ".join(argv))
        return
    for argv in commands:
        result = runner.run(argv, timeout_s=60)
        if not result.ok:
            raise CommandFailed(result, argv[1])
        report.step("ran " + " ".join(argv))


# --------------------------------------------------------------------------- members


def _member_config(member_id: str) -> str:
    config = SnoozeHireConfig(member_id=member_id)
    return dump_yaml(config.model_dump(mode="json", include={"schema_version", "member_id"}))


def add_member(
    layout: ServerLayout,
    runner: CommandRunner,
    *,
    member_id: str,
    display_name: str,
    role: MemberRole = MemberRole.MEMBER,
    tailscale_login: str | None = None,
    start: bool = True,
    now: datetime,
) -> OpReport:
    """Add a member: a static worker service with its own volume, network and token."""
    validate_member_id(member_id)
    state = layout.load_state()
    if state.member(member_id) is not None:
        msg = f"member {member_id!r} already exists"
        raise ServerOpError(msg)
    if tailscale_login and any(m.tailscale_login == tailscale_login for m in state.members):
        msg = f"the Tailscale login {tailscale_login!r} already belongs to another member"
        raise ServerOpError(msg)
    if state.next_index > 250:
        msg = "this server has used all 250 member slots"
        raise ServerOpError(msg)
    record = MemberRecord(
        id=member_id,
        display_name=display_name,
        role=role,
        tailscale_login=tailscale_login,
        index=state.next_index,
        added_at=now,
    )
    report = OpReport()
    create_text_secret(
        layout.supervisor_token_file(member_id), new_supervisor_token(), overwrite=True
    )
    create_text_secret(layout.vnc_password_file(member_id), new_vnc_password(), overwrite=True)
    report.step("created the worker's supervisor token and VNC password")
    ensure_private_dir(layout.worker_home(member_id))
    ensure_private_dir(layout.member_runs_dir(member_id))
    config_file = layout.member_config_file(member_id)
    if not config_file.exists():
        ensure_private_dir(config_file.parent)
        config_file.write_text(_member_config(member_id), encoding="utf-8")
        report.step(f"wrote a starter config for {member_id}")
    state.next_index += 1
    state.members = [*state.members, record]
    layout.save_state(state)
    report.step("wrote " + ", ".join(write_generated(layout, state)))
    if start:
        _compose(
            runner,
            layout,
            "up",
            "--detach",
            "--remove-orphans",
            ENGINE_SERVICE,
            worker_service(member_id),
            what="compose up",
        )
        report.step(f"started {worker_service(member_id)} (the engine restarted to join it)")
    report.warn(
        f"Next: {display_name} opens the console over Tailscale to finish setup "
        "(resume, Claude token, Gmail app password, LinkedIn sign-in)."
    )
    return report


def remove_member(
    layout: ServerLayout,
    runner: CommandRunner,
    *,
    member_id: str,
    purge: bool = False,
    running: bool = True,
    now: datetime,
) -> OpReport:
    """Remove a member's worker and revoke its token; ``purge`` also deletes their data."""
    del now  # reserved for the audit trail
    state = layout.load_state()
    if state.member(member_id) is None:
        msg = f"no member {member_id!r}"
        raise ServerOpError(msg)
    report = OpReport()
    service = worker_service(member_id)
    if running:
        _compose(runner, layout, "rm", "--stop", "--force", service, what=f"remove {service}")
        report.step(f"stopped and removed {service}")
    if purge and running:
        _compose(
            runner,
            layout,
            "run",
            "--rm",
            "--no-deps",
            ENGINE_SERVICE,
            "snoozehire",
            "store",
            "delete",
            "--member",
            member_id,
            "--mode",
            "server",
            "--data-dir",
            ENGINE_DATA_DIR,
            "--yes",
            what="delete member rows",
        )
        report.step(f"deleted {member_id}'s database rows")
    state.members = [m for m in state.members if m.id != member_id]
    layout.save_state(state)
    report.step("wrote " + ", ".join(write_generated(layout, state)))
    for path in (layout.supervisor_token_file(member_id), layout.vnc_password_file(member_id)):
        path.unlink(missing_ok=True)
    report.step("revoked the worker token")
    if running:
        _compose(
            runner, layout, "up", "--detach", "--remove-orphans", ENGINE_SERVICE, what="compose up"
        )
        report.step("restarted the engine without the member's network")
    if purge:
        for path in (
            layout.worker_home(member_id),
            layout.member_runs_dir(member_id),
            layout.member_config_file(member_id).parent,
        ):
            shutil.rmtree(path, ignore_errors=True)
        report.step("deleted the member's browser profile, runs, config and evidence")
        if not running:
            report.warn(
                "database rows were kept: run snoozehire store delete for this member "
                "inside the engine"
            )
    else:
        report.warn(
            f"{member_id}'s data was kept (browser profile, config, evidence, database rows); "
            "use --purge to delete it"
        )
    return report


# --------------------------------------------------------------------------- backup


def run_backup(
    layout: ServerLayout,
    runner: CommandRunner,
    *,
    now: datetime,
    online: bool = False,
    keep: int | None = 14,
    running: bool = True,
) -> OpReport:
    """Write an encrypted backup (SEC4).

    Offline (default): stop the stack, archive, start it again. Online: ask the engine
    for a consistent database snapshot first, then archive while everything runs.
    """
    key = load_key_file(layout.backup_key_file)
    state = layout.load_state()
    report = OpReport()
    if online and running:
        _compose(
            runner,
            layout,
            "exec",
            "-T",
            ENGINE_SERVICE,
            "snoozehire",
            "store",
            "backup",
            f"{ENGINE_DATA_DIR}/{backups.SNAPSHOT_NAME}",
            "--mode",
            "server",
            "--data-dir",
            ENGINE_DATA_DIR,
            what="database snapshot",
        )
        report.backup = backups.create_backup(layout, key, now=now, snapshot=True)
    else:
        if running:
            _compose(runner, layout, "stop", what="compose stop")
        try:
            report.backup = backups.create_backup(layout, key, now=now)
        finally:
            if running:
                _compose(runner, layout, "start", what="compose start")
    report.step(f"wrote {report.backup}")
    state.last_backup = report.backup.name
    layout.save_state(state)
    if keep is not None:
        for path in backups.prune_backups(layout, keep):
            report.step(f"pruned {path.name}")
    return report


def _ensure_member_files(layout: ServerLayout, state: ServerState, report: OpReport) -> None:
    """Re-issue worker secrets and folders a restored state needs (never in backups)."""
    issued: list[str] = []
    for member in state.members:
        if not member.active:
            continue
        for path, make in (
            (layout.supervisor_token_file(member.id), new_supervisor_token),
            (layout.vnc_password_file(member.id), new_vnc_password),
        ):
            if not path.exists():
                create_text_secret(path, make())
                issued.append(member.id)
        ensure_private_dir(layout.worker_home(member.id))
        ensure_private_dir(layout.member_runs_dir(member.id))
    for member_id in dict.fromkeys(issued):
        report.step(f"issued a new worker token and VNC password for {member_id}")
    if issued:
        report.warn(
            "members with new worker secrets keep their data; if their browser profile was "
            "lost too, they sign in to LinkedIn again from the console"
        )


def restore(
    layout: ServerLayout, runner: CommandRunner, archive: Path, *, now: datetime
) -> OpReport:
    """Stop the stack, restore ``archive`` (keys are kept), regenerate and start."""
    key = load_key_file(layout.backup_key_file)
    backups.verify_backup(archive, key)
    report = OpReport()
    _compose(runner, layout, "stop", what="compose stop")
    previous = backups.restore_backup(layout, archive, key, now=now)
    report.step(f"restored {archive.name}; the previous data is in {previous.name}/")
    state = layout.load_state()
    _ensure_member_files(layout, state, report)
    report.step("wrote " + ", ".join(write_generated(layout, state)))
    if not layout.kek_file.exists():
        report.warn("data/keys/kek.key is missing: copy it back from your offline key backup")
    _compose(runner, layout, "up", "--detach", "--remove-orphans", what="compose up")
    report.step("started the restored stack")
    return report


# --------------------------------------------------------------------------- update


def update(
    layout: ServerLayout, runner: CommandRunner, *, now: datetime, tag: str | None = None
) -> OpReport:
    """Pull the new pinned images, back up, migrate, restart (IN4, ADR-0011).

    The images are pulled while the old stack still runs, so a failed pull changes
    nothing. Then the stack stops and is backed up; that archive is recorded as
    ``pre_update_backup`` before anything else changes. A failed backup starts the old
    stack again; after a failed migration the stack stays down and ``rollback``
    restores the pre-update archive.
    """
    state = layout.load_state()
    key = load_key_file(layout.backup_key_file)
    report = OpReport()
    target = default_images(tag, state.image_registry)
    _pull(runner, target)
    pinned = _pin_images(runner, target)
    report.step(f"pulled {pinned.engine} and {pinned.worker}")
    _compose(runner, layout, "stop", what="compose stop")
    report.step("stopped the stack")
    try:
        archive = backups.create_backup(layout, key, now=now)
    except Exception as exc:
        _compose(runner, layout, "up", "--detach", "--remove-orphans", what="restart old stack")
        msg = f"update aborted, the previous version was started again: {exc}"
        raise ServerOpError(msg) from exc
    report.backup = archive
    state.pre_update_backup = state.last_backup = archive.name
    layout.save_state(state)
    report.step(f"backed up to {archive.name}")
    env = {**os.environ, "SNOOZEHIRE_ENGINE_IMAGE": pinned.engine}
    try:
        _compose(
            runner,
            layout,
            "run",
            "--rm",
            "--no-deps",
            ENGINE_SERVICE,
            "snoozehire",
            "store",
            "migrate",
            "--mode",
            "server",
            "--data-dir",
            ENGINE_DATA_DIR,
            what="database migration",
            env=env,
        )
    except CommandFailed as exc:
        msg = (
            f"the database migration failed, so the stack was left stopped: {exc}. "
            f"Run: snoozehire server rollback (restores {archive.name})"
        )
        raise ServerOpError(msg) from exc
    report.step("migrated the database")
    state.image_history = [*state.image_history, state.images][-10:]
    state.images = pinned
    state.last_update = now
    layout.save_state(state)
    write_generated(layout, state)
    _compose(runner, layout, "up", "--detach", "--remove-orphans", what="compose up")
    report.step("restarted with the new images")
    return report


def rollback(
    layout: ServerLayout, runner: CommandRunner, *, now: datetime, archive: Path | None = None
) -> OpReport:
    """Restore the pre-update backup, which also brings back the previous image digests.

    Nightly backups never move this pointer: rollback always undoes the last update.
    """
    state = layout.load_state()
    if archive is None:
        if state.pre_update_backup is None:
            msg = "no update backup is recorded; pass --archive to restore a specific backup"
            raise ServerOpError(msg)
        archive = layout.backups_dir / state.pre_update_backup
    return restore(layout, runner, archive, now=now)


def export_keys(layout: ServerLayout, target: Path) -> list[Path]:
    """Copy the key-encryption key and the backup key to ``target`` for offline storage."""
    target = target.resolve()
    if target.is_relative_to(layout.root.resolve()):
        msg = "export the keys outside the install directory (e.g. a USB drive)"
        raise ServerOpError(msg)
    ensure_private_dir(target)
    copied: list[Path] = []
    for source in (layout.kek_file, layout.backup_key_file):
        load_key_file(source)  # validates format and permissions
        dest = target / source.name
        if dest.exists():
            msg = f"{dest} already exists; choose an empty directory"
            raise ServerOpError(msg)
        shutil.copyfile(source, dest)
        if os.name != "nt":
            dest.chmod(0o600)
        copied.append(dest)
    return copied
