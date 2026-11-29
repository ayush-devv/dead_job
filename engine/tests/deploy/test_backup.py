"""Encrypted backups: the stream format, what an archive holds and never holds, restore
(SEC1, SEC4, IN4, PV6, ADR-0007)."""

from __future__ import annotations

import io
import json
import secrets
import struct
import tarfile
from datetime import timedelta
from pathlib import Path

import pytest

from snoozehire.server import backup as backups
from snoozehire.server.backup import (
    BackupCorrupt,
    create_backup,
    decrypt_stream,
    encrypt_stream,
    list_backups,
    prune_backups,
    read_manifest,
    restore_backup,
    verify_backup,
)
from snoozehire.server.keys import load_key_file, read_text_secret
from snoozehire.server.ops import InstallOptions, add_member, install
from snoozehire.server.state import ServerLayout
from tests.deploy.helpers import NOW, FakeRunner

_HEADER = len(b"SHBK\x01") + 16 + 7


# --------------------------------------------------------------------------- stream


def _seal(data: bytes, key: bytes) -> bytes:
    sink = io.BytesIO()
    writer = encrypt_stream(sink, key)
    writer.write(data)
    writer.finish()
    return sink.getvalue()


def _open(blob: bytes, key: bytes) -> bytes:
    return decrypt_stream(io.BytesIO(blob), key).read()


def _chunks(blob: bytes) -> list[bytes]:
    out: list[bytes] = []
    pos = _HEADER
    while pos < len(blob):
        (length,) = struct.unpack(">I", blob[pos + 1 : pos + 5])
        out.append(blob[pos : pos + 5 + length])
        pos += 5 + length
    return out


@pytest.fixture
def small_chunks(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(backups, "_CHUNK", 64)


@pytest.fixture
def key() -> bytes:
    return secrets.token_bytes(32)


@pytest.mark.usefixtures("small_chunks")
@pytest.mark.parametrize("size", [0, 1, 63, 64, 65, 1000])
def test_stream_round_trip_across_chunk_boundaries(key: bytes, size: int) -> None:
    data = secrets.token_bytes(size)
    blob = _seal(data, key)
    if size >= 32:  # short random strings can occur in ciphertext by chance
        assert data not in blob
    assert _open(blob, key) == data
    reader = decrypt_stream(io.BytesIO(blob), key)
    assert b"".join(iter(lambda: reader.read(7), b"")) == data


@pytest.mark.usefixtures("small_chunks")
def test_tampering_reordering_truncation_and_trailing_data_are_detected(key: bytes) -> None:
    blob = _seal(secrets.token_bytes(300), key)
    header, chunks = blob[:_HEADER], _chunks(blob)
    assert len(chunks) == 5
    flipped = bytearray(blob)
    flipped[_HEADER + 20] ^= 0x01
    cases = {
        "authentication": bytes(flipped),
        "authentication ": header + chunks[1] + chunks[0] + b"".join(chunks[2:]),
        "truncated": header + b"".join(chunks[:-1]),
        "truncated ": blob[:-3],
        "final chunk": blob + b"x",
    }
    promoted = bytearray(header + b"".join(chunks[:2]))
    promoted[_HEADER + len(chunks[0])] = 1  # claim chunk 2 is the last one
    cases["authentication  "] = bytes(promoted)
    for fragment, bad in cases.items():
        with pytest.raises(BackupCorrupt, match=fragment.strip()):
            _open(bad, key)


def test_wrong_key_and_foreign_files_are_refused(key: bytes) -> None:
    blob = _seal(b"hello", key)
    with pytest.raises(BackupCorrupt, match="made with backup key"):
        _open(blob, secrets.token_bytes(32))
    with pytest.raises(BackupCorrupt, match="not a SnoozeHire backup"):
        _open(b"PK\x03\x04 a zip file, not a backup", key)


def test_the_streams_are_one_way(key: bytes) -> None:
    sink = io.BytesIO()
    writer = encrypt_stream(sink, key)
    with pytest.raises(io.UnsupportedOperation):
        writer.read()
    with pytest.raises(io.UnsupportedOperation):
        writer.seek(0)
    writer.finish()
    with pytest.raises(ValueError, match="after finish"):
        writer.write(b"x")
    with pytest.raises(io.UnsupportedOperation):
        decrypt_stream(io.BytesIO(sink.getvalue()), key).write(b"x")


# --------------------------------------------------------------------------- archives


@pytest.fixture
def layout(tmp_path: Path) -> ServerLayout:
    """A real install with one member and some data, made without Docker."""
    layout = ServerLayout(tmp_path / "srv")
    runner = FakeRunner()
    install(layout, InstallOptions(), runner, now=NOW)
    add_member(layout, runner, member_id="asha", display_name="Asha Test", now=NOW)
    data = layout.data_dir
    (data / "snoozehire.db").write_bytes(b"LIVE-DB")
    (data / "snoozehire.db-wal").write_bytes(b"LIVE-WAL")
    evidence = data / "members" / "asha" / "evidence"
    evidence.mkdir(parents=True)
    (evidence / "confirmation.png").write_bytes(b"\x89PNG fake")
    (layout.worker_home("asha") / "Cookies").write_text("li_at=session", encoding="utf-8")
    run = layout.member_runs_dir("asha") / "r1"
    run.mkdir(parents=True)
    (run / "page.txt").write_text("untrusted page text", encoding="utf-8")
    return layout


def _backup_key(layout: ServerLayout) -> bytes:
    return load_key_file(layout.backup_key_file)


def _plaintext(path: Path, key: bytes) -> bytes:
    with path.open("rb") as source:
        return decrypt_stream(source, key).read()


def test_archive_holds_state_and_data_but_never_keys_tokens_or_sessions(
    layout: ServerLayout,
) -> None:
    key = _backup_key(layout)
    archive = create_backup(layout, key, now=NOW)
    assert archive.name == "snoozehire-20261129T230000Z.shbk"
    names = set(verify_backup(archive, key))
    assert {
        "snoozehire-backup.json",
        "server.json",
        "compose.yaml",
        "workers.json",
        "data/snoozehire.db",
        "data/snoozehire.db-wal",
        "data/server.yaml",
        "data/members/asha/evidence/confirmation.png",
    } <= names
    for name in names:
        assert not name.startswith(("data/keys", "secrets", "workers/", "runs/")), name
        assert name != ".env"
    plain = _plaintext(archive, key)
    for secret in (
        read_text_secret(layout.supervisor_token_file("asha")),
        read_text_secret(layout.vnc_password_file("asha")),
        layout.kek_file.read_text(encoding="utf-8").strip(),
        layout.backup_key_file.read_text(encoding="utf-8").strip(),
        "li_at=session",
        "untrusted page text",
    ):
        assert secret.encode() not in plain
    assert b"LIVE-DB" not in archive.read_bytes()  # encrypted on disk
    manifest = read_manifest(archive, key)
    assert manifest["format"] == 1
    assert manifest["online_snapshot"] is False
    assert not list(layout.backups_dir.glob("*.partial"))


def test_online_snapshot_replaces_the_live_database(layout: ServerLayout) -> None:
    key = _backup_key(layout)
    with pytest.raises(FileNotFoundError, match="snapshot is missing"):
        create_backup(layout, key, now=NOW, snapshot=True)
    snapshot = layout.data_dir / backups.SNAPSHOT_NAME
    snapshot.write_bytes(b"CONSISTENT-SNAPSHOT")
    archive = create_backup(layout, key, now=NOW, snapshot=True)
    assert not snapshot.exists()
    names = verify_backup(archive, key)
    assert "data/snoozehire.db-wal" not in names
    assert backups.SNAPSHOT_NAME not in "".join(names)
    with tarfile.open(fileobj=io.BytesIO(_plaintext(archive, key)), mode="r:gz") as tar:
        handle = tar.extractfile("data/snoozehire.db")
        assert handle is not None
        assert handle.read() == b"CONSISTENT-SNAPSHOT"
    assert read_manifest(archive, key)["online_snapshot"] is True


def test_restore_moves_current_data_aside_and_keeps_the_keys(layout: ServerLayout) -> None:
    key = _backup_key(layout)
    kek = layout.kek_file.read_bytes()
    archive = create_backup(layout, key, now=NOW)
    (layout.data_dir / "snoozehire.db").write_bytes(b"CHANGED-AFTER-BACKUP")
    (layout.data_dir / "new.txt").write_text("new", encoding="utf-8")
    previous = restore_backup(layout, archive, key, now=NOW + timedelta(hours=1))
    assert (layout.data_dir / "snoozehire.db").read_bytes() == b"LIVE-DB"
    assert not (layout.data_dir / "new.txt").exists()
    assert (previous / "data" / "new.txt").read_text(encoding="utf-8") == "new"
    assert layout.kek_file.read_bytes() == kek
    assert layout.load_state().member("asha") is not None
    assert not list(layout.root.glob(".restore-*"))


def test_a_corrupt_archive_changes_nothing(layout: ServerLayout) -> None:
    key = _backup_key(layout)
    archive = create_backup(layout, key, now=NOW)
    blob = bytearray(archive.read_bytes())
    blob[-10] ^= 0xFF
    archive.write_bytes(bytes(blob))
    (layout.data_dir / "snoozehire.db").write_bytes(b"CURRENT")
    with pytest.raises(BackupCorrupt):
        restore_backup(layout, archive, key, now=NOW)
    assert (layout.data_dir / "snoozehire.db").read_bytes() == b"CURRENT"
    assert not list(layout.root.glob("before-restore-*"))


def test_an_archive_with_a_path_escape_is_refused(layout: ServerLayout, key: bytes) -> None:
    archive = layout.backups_dir / "snoozehire-evil.shbk"
    with archive.open("wb") as sink:
        writer = encrypt_stream(sink, key)
        with tarfile.open(fileobj=writer, mode="w|gz") as tar:
            for name, body in (
                ("snoozehire-backup.json", json.dumps({"format": 1}).encode()),
                ("../../escaped.txt", b"pwned"),
            ):
                info = tarfile.TarInfo(name)
                info.size = len(body)
                tar.addfile(info, io.BytesIO(body))
        writer.finish()
    with pytest.raises(BackupCorrupt):
        restore_backup(layout, archive, key, now=NOW)
    assert not (layout.root.parent / "escaped.txt").exists()
    assert not (layout.root.parent.parent / "escaped.txt").exists()


def test_list_and_prune(layout: ServerLayout) -> None:
    key = _backup_key(layout)
    made = [create_backup(layout, key, now=NOW + timedelta(days=d)) for d in range(4)]
    assert [b.path for b in list_backups(layout)] == made
    assert prune_backups(layout, 2) == made[:2]
    assert [b.path for b in list_backups(layout)] == made[2:]
    with pytest.raises(ValueError, match="at least one"):
        prune_backups(layout, 0)
