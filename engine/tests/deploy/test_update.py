"""``update`` / ``rollback`` / ``backup`` / ``restore`` / ``export-keys`` with a fake
command runner (TM1, IN4, SEC4, ADR-0011)."""

from __future__ import annotations

import os
import stat
from datetime import timedelta
from pathlib import Path

import pytest

from snoozehire.server import backup as backups
from snoozehire.server.keys import read_text_secret
from snoozehire.server.ops import (
    InstallOptions,
    ServerOpError,
    add_member,
    export_keys,
    install,
    restore,
    rollback,
    run_backup,
    update,
)
from snoozehire.server.runner import CommandFailed, CommandResult
from snoozehire.server.state import ImageSet, ServerLayout
from tests.deploy.helpers import NOW, FakeRunner, fake_digest

NEW_ENGINE = "ghcr.io/ayush-devv/snoozehire-engine:0.2.0"
LATER = NOW + timedelta(days=1)


@pytest.fixture
def layout(tmp_path: Path) -> ServerLayout:
    layout = ServerLayout(tmp_path / "srv")
    runner = FakeRunner()
    install(layout, InstallOptions(), runner, now=NOW)
    add_member(layout, runner, member_id="asha", display_name="Asha Test", now=NOW)
    (layout.data_dir / "snoozehire.db").write_bytes(b"DB-V1")
    return layout


def _compose(runner: FakeRunner, verb: str) -> int:
    """Index of the first ``docker compose ... <verb>`` call."""
    for i, call in enumerate(runner.calls):
        if call[:2] == ("docker", "compose") and verb in call[call.index("--env-file") + 2 :]:
            return i
    msg = f"no compose {verb}"
    raise ValueError(msg)


def _ran_compose(runner: FakeRunner, verb: str) -> bool:
    try:
        _compose(runner, verb)
    except ValueError:
        return False
    return True


def _fail_backup(*_: object, **__: object) -> Path:
    msg = "disk full"
    raise OSError(msg)


# --------------------------------------------------------------------------- update


def test_update_pulls_first_then_backs_up_migrates_and_restarts(layout: ServerLayout) -> None:
    old = layout.load_state().images
    runner = FakeRunner()
    report = update(layout, runner, now=LATER, tag="0.2.0")
    order = [
        runner.index(f"docker pull {NEW_ENGINE}"),
        runner.index("image inspect"),
        _compose(runner, "stop"),
        runner.index("store migrate"),
        _compose(runner, "up"),
    ]
    assert order == sorted(order)
    state = layout.load_state()
    assert state.images.engine == fake_digest(NEW_ENGINE)
    assert state.image_history[-1] == old
    assert state.last_update == LATER
    assert report.backup is not None
    assert report.backup.is_file()
    assert state.pre_update_backup == state.last_backup == report.backup.name
    env = layout.env_file.read_text(encoding="utf-8")
    assert f"SNOOZEHIRE_ENGINE_IMAGE={fake_digest(NEW_ENGINE)}" in env
    migrate_env = runner.envs[runner.index("store migrate")]
    assert migrate_env is not None
    assert migrate_env["SNOOZEHIRE_ENGINE_IMAGE"] == fake_digest(NEW_ENGINE)
    migrate = runner.calls[runner.index("store migrate")]
    assert migrate[-4:] == ("--mode", "server", "--data-dir", "/data")


def test_update_pulls_from_the_registry_the_install_chose(tmp_path: Path) -> None:
    layout = ServerLayout(tmp_path / "own")
    options = InstallOptions(image_tag="dev", image_registry="localhost:5000")
    install(layout, options, FakeRunner(), now=NOW)
    runner = FakeRunner()
    update(layout, runner, now=LATER, tag="dev2")
    assert runner.ran("docker pull localhost:5000/snoozehire-engine:dev2")
    assert not runner.ran("ghcr.io")
    state = layout.load_state()
    assert state.images.engine == fake_digest("localhost:5000/snoozehire-engine:dev2")


def test_a_failed_pull_changes_nothing(layout: ServerLayout) -> None:
    before = layout.state_file.read_text(encoding="utf-8")
    runner = FakeRunner()
    runner.fail("docker pull")
    with pytest.raises(CommandFailed, match="pull"):
        update(layout, runner, now=LATER, tag="0.2.0")
    assert not _ran_compose(runner, "stop")
    assert layout.state_file.read_text(encoding="utf-8") == before
    assert not backups.list_backups(layout)


def test_a_failed_backup_restarts_the_old_stack(
    layout: ServerLayout, monkeypatch: pytest.MonkeyPatch
) -> None:
    old = layout.load_state().images
    monkeypatch.setattr(backups, "create_backup", _fail_backup)
    runner = FakeRunner()
    with pytest.raises(ServerOpError, match="previous version was started again: disk full"):
        update(layout, runner, now=LATER, tag="0.2.0")
    assert _compose(runner, "stop") < _compose(runner, "up")
    assert not runner.ran("store migrate")
    state = layout.load_state()
    assert state.images == old
    assert state.pre_update_backup is None


def test_a_failed_migration_leaves_the_stack_down_and_rollback_restores_it(
    layout: ServerLayout,
) -> None:
    old = layout.load_state().images
    runner = FakeRunner()
    runner.fail("store migrate")
    with pytest.raises(ServerOpError, match="snoozehire server rollback") as info:
        update(layout, runner, now=LATER, tag="0.2.0")
    assert not _ran_compose(runner, "up")
    state = layout.load_state()
    assert state.images == old
    archive = state.pre_update_backup
    assert archive is not None
    assert archive in str(info.value)
    (layout.data_dir / "snoozehire.db").write_bytes(b"HALF-MIGRATED")
    report = rollback(layout, FakeRunner(), now=LATER + timedelta(minutes=5))
    assert any(f"restored {archive}" in s for s in report.steps)
    assert (layout.data_dir / "snoozehire.db").read_bytes() == b"DB-V1"


def test_rollback_undoes_the_update_even_after_a_nightly_backup(layout: ServerLayout) -> None:
    old = layout.load_state().images
    update(layout, FakeRunner(), now=LATER, tag="0.2.0")
    pre_update = layout.load_state().pre_update_backup
    (layout.data_dir / "snoozehire.db").write_bytes(b"DB-V2")
    nightly = run_backup(layout, FakeRunner(), now=LATER + timedelta(hours=8))
    assert nightly.backup is not None
    state = layout.load_state()
    assert state.last_backup == nightly.backup.name
    assert state.pre_update_backup == pre_update
    rollback(layout, FakeRunner(), now=LATER + timedelta(hours=9))
    restored = layout.load_state()
    assert restored.images == old
    assert (layout.data_dir / "snoozehire.db").read_bytes() == b"DB-V1"
    assert f"SNOOZEHIRE_ENGINE_IMAGE={old.engine}" in layout.env_file.read_text(encoding="utf-8")


def test_rollback_needs_an_update_backup(layout: ServerLayout) -> None:
    run_backup(layout, FakeRunner(), now=LATER)
    with pytest.raises(ServerOpError, match="no update backup"):
        rollback(layout, FakeRunner(), now=LATER)


# --------------------------------------------------------------------------- backup


def test_offline_backup_stops_and_always_starts_again(
    layout: ServerLayout, monkeypatch: pytest.MonkeyPatch
) -> None:
    runner = FakeRunner()
    report = run_backup(layout, runner, now=LATER)
    assert _compose(runner, "stop") < _compose(runner, "start")
    assert report.backup is not None
    assert layout.load_state().last_backup == report.backup.name
    monkeypatch.setattr(backups, "create_backup", _fail_backup)
    failing = FakeRunner()
    with pytest.raises(OSError, match="disk full"):
        run_backup(layout, failing, now=LATER + timedelta(hours=1))
    assert _compose(failing, "stop") < _compose(failing, "start")


def test_online_backup_snapshots_without_stopping(layout: ServerLayout) -> None:
    runner = FakeRunner()

    def snapshot(args: tuple[str, ...]) -> CommandResult:
        (layout.data_dir / backups.SNAPSHOT_NAME).write_bytes(b"SNAPSHOT")
        return CommandResult(args, 0, "")

    runner.on("store backup", snapshot)
    report = run_backup(layout, runner, now=LATER, online=True)
    assert not _ran_compose(runner, "stop")
    call = runner.calls[runner.index("store backup")]
    assert call[call.index("backup") + 1] == f"/data/{backups.SNAPSHOT_NAME}"
    assert report.backup is not None
    assert backups.read_manifest(report.backup, _key(layout))["online_snapshot"] is True


def test_backups_are_pruned(layout: ServerLayout) -> None:
    for hours in range(4):
        run_backup(layout, FakeRunner(), now=LATER + timedelta(hours=hours), keep=2)
    assert len(backups.list_backups(layout)) == 2


def _key(layout: ServerLayout) -> bytes:
    from snoozehire.server.keys import load_key_file

    return load_key_file(layout.backup_key_file)


# --------------------------------------------------------------------------- restore


def test_restore_reissues_worker_secrets_that_backups_never_hold(layout: ServerLayout) -> None:
    archive = run_backup(layout, FakeRunner(), now=LATER).backup
    assert archive is not None
    token = layout.supervisor_token_file("asha")
    vnc = layout.vnc_password_file("asha")
    old_token = read_text_secret(token)
    token.unlink()  # e.g. a fresh machine, or the member was removed after the backup
    vnc.unlink()
    runner = FakeRunner()
    report = restore(layout, runner, archive, now=LATER + timedelta(hours=1))
    assert token.is_file()
    assert vnc.is_file()
    assert read_text_secret(token) != old_token
    if os.name != "nt":
        assert stat.S_IMODE(token.stat().st_mode) == 0o600
    assert any("new worker token" in s for s in report.steps)
    assert _compose(runner, "stop") < _compose(runner, "up")


def test_restore_keeps_existing_worker_secrets(layout: ServerLayout) -> None:
    archive = run_backup(layout, FakeRunner(), now=LATER).backup
    assert archive is not None
    token = read_text_secret(layout.supervisor_token_file("asha"))
    report = restore(layout, FakeRunner(), archive, now=LATER + timedelta(hours=1))
    assert read_text_secret(layout.supervisor_token_file("asha")) == token
    assert not any("new worker token" in s for s in report.steps)


def test_restore_refuses_a_foreign_archive_before_stopping(layout: ServerLayout) -> None:
    other = ServerLayout(layout.root.parent / "other")
    install(other, InstallOptions(), FakeRunner(), now=NOW)
    archive = run_backup(other, FakeRunner(), now=LATER).backup
    assert archive is not None
    runner = FakeRunner()
    with pytest.raises(backups.BackupCorrupt, match="made with backup key"):
        restore(layout, runner, archive, now=LATER)
    assert runner.calls == []


# --------------------------------------------------------------------------- keys


def test_export_keys(layout: ServerLayout, tmp_path: Path) -> None:
    with pytest.raises(ServerOpError, match="outside the install"):
        export_keys(layout, layout.root / "keys-copy")
    target = tmp_path / "usb" / "keys"
    copied = export_keys(layout, target)
    assert [p.name for p in copied] == ["kek.key", "backup.key"]
    assert copied[0].read_bytes() == layout.kek_file.read_bytes()
    if os.name != "nt":
        assert all(stat.S_IMODE(p.stat().st_mode) == 0o600 for p in copied)
    with pytest.raises(ServerOpError, match="already exists"):
        export_keys(layout, target)


def test_images_record_is_pinned_after_update(layout: ServerLayout) -> None:
    update(layout, FakeRunner(), now=LATER, tag="0.2.0")
    images = layout.load_state().images
    assert isinstance(images, ImageSet)
    assert images.pinned
