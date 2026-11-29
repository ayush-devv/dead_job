"""Encrypted backups of a team server install (SEC1, SEC4, IN4, PV6, ADR-0007).

An archive holds the deploy state and the engine data directory (database, members'
configs and evidence) and **never** holds:

* ``data/keys/`` (the key-encryption key: back it up offline, separately),
* ``secrets/`` (backup key, supervisor tokens, VNC passwords) and ``.env``,
* ``workers/`` (browser profiles hold live sign-in sessions) and ``runs/``.

The tar stream is encrypted on the fly with AES-256-GCM in 1 MiB chunks (no plain
copy ever touches the disk). Each chunk's nonce carries a counter and a "last chunk"
flag, so reordering, truncation and tampering are all detected on restore.
"""

from __future__ import annotations

import io
import json
import secrets
import shutil
import struct
import tarfile
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import BinaryIO

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

import snoozehire
from snoozehire.contracts.errors import SnoozeHireError

from .keys import key_fingerprint
from .state import ServerLayout, timestamp

__all__ = [
    "BACKUP_SUFFIX",
    "BackupCorrupt",
    "BackupInfo",
    "create_backup",
    "decrypt_stream",
    "encrypt_stream",
    "list_backups",
    "prune_backups",
    "read_manifest",
    "restore_backup",
    "verify_backup",
]

BACKUP_SUFFIX = ".shbk"
MANIFEST = "snoozehire-backup.json"
SNAPSHOT_NAME = ".backup-snapshot.db"
"""An online database snapshot inside ``data/``; archived as ``data/snoozehire.db``."""

_MAGIC = b"SHBK\x01"
_CHUNK = 1 << 20
_PREFIX_BYTES = 7
_LIVE_DB = ("snoozehire.db", "snoozehire.db-wal", "snoozehire.db-shm", "snoozehire.db-journal")
_TOP_LEVEL = ("server.json", "compose.yaml", "workers.json")


class BackupCorrupt(SnoozeHireError):
    """The archive is truncated, tampered with, or was made with another key."""

    code = "backup_corrupt"


@dataclass(frozen=True, slots=True)
class BackupInfo:
    """One backup archive on disk."""

    path: Path
    size: int


# --------------------------------------------------------------------------- crypto stream


def _nonce(prefix: bytes, counter: int, last: bool) -> bytes:
    return prefix + struct.pack(">I", counter) + (b"\x01" if last else b"\x00")


class _Unseekable:
    """The parts of the file protocol a streaming ``tarfile`` may touch."""

    _position: int = 0

    def tell(self) -> int:
        return self._position

    def seek(self, pos: int, /) -> object:
        msg = "an encrypted backup stream is not seekable"
        raise io.UnsupportedOperation(msg)

    def close(self) -> object:
        return None


class _EncryptingWriter(_Unseekable):
    """A write-only stream that encrypts everything written to it in chunks."""

    def __init__(self, sink: BinaryIO, key: bytes) -> None:
        self._sink = sink
        self._aead = AESGCM(key)
        self._prefix = secrets.token_bytes(_PREFIX_BYTES)
        self._header = _MAGIC + key_fingerprint(key).encode("ascii") + self._prefix
        self._buffer = bytearray()
        self._counter = 0
        self._finished = False
        sink.write(self._header)

    def read(self, size: int = -1, /) -> bytes:
        msg = "an encrypting stream is write-only"
        raise io.UnsupportedOperation(msg)

    def write(self, data: bytes, /) -> int:
        if self._finished:
            msg = "write after finish"
            raise ValueError(msg)
        self._buffer.extend(data)
        self._position += len(data)
        while len(self._buffer) > _CHUNK:
            self._emit(bytes(self._buffer[:_CHUNK]), last=False)
            del self._buffer[:_CHUNK]
        return len(data)

    def _emit(self, plain: bytes, *, last: bool) -> None:
        if self._counter >= 2**32:
            msg = "backup too large"
            raise ValueError(msg)
        sealed = self._aead.encrypt(_nonce(self._prefix, self._counter, last), plain, self._header)
        self._sink.write((b"\x01" if last else b"\x00") + struct.pack(">I", len(sealed)) + sealed)
        self._counter += 1

    def finish(self) -> None:
        """Write the final chunk; the stream is then complete."""
        if not self._finished:
            self._emit(bytes(self._buffer), last=True)
            self._buffer.clear()
            self._finished = True


class _DecryptingReader(_Unseekable):
    """A read-only stream that authenticates and decrypts an encrypted archive."""

    def __init__(self, source: BinaryIO, key: bytes) -> None:
        self._source = source
        self._aead = AESGCM(key)
        header = source.read(len(_MAGIC) + 16 + _PREFIX_BYTES)
        if len(header) != len(_MAGIC) + 16 + _PREFIX_BYTES or not header.startswith(_MAGIC):
            msg = "not a SnoozeHire backup archive"
            raise BackupCorrupt(msg)
        key_id = header[len(_MAGIC) : len(_MAGIC) + 16].decode("ascii", "replace")
        if key_id != key_fingerprint(key):
            msg = f"this archive was made with backup key {key_id}, not the one loaded"
            raise BackupCorrupt(msg)
        self._header = header
        self._prefix = header[-_PREFIX_BYTES:]
        self._buffer = b""
        self._counter = 0
        self._done = False

    def write(self, data: bytes, /) -> int:
        msg = "a decrypting stream is read-only"
        raise io.UnsupportedOperation(msg)

    def _next_chunk(self) -> None:
        head = self._source.read(5)
        if len(head) != 5:
            msg = "the archive is truncated"
            raise BackupCorrupt(msg)
        last = head[0] == 1
        (length,) = struct.unpack(">I", head[1:])
        if length > _CHUNK + 16:
            msg = "the archive has an oversized chunk"
            raise BackupCorrupt(msg)
        sealed = self._source.read(length)
        if len(sealed) != length:
            msg = "the archive is truncated"
            raise BackupCorrupt(msg)
        try:
            plain = self._aead.decrypt(
                _nonce(self._prefix, self._counter, last), sealed, self._header
            )
        except InvalidTag:
            msg = "the archive failed authentication (tampered, reordered or wrong key)"
            raise BackupCorrupt(msg) from None
        self._counter += 1
        self._buffer += plain
        if last:
            self._done = True
            if self._source.read(1):
                msg = "the archive has data after its final chunk"
                raise BackupCorrupt(msg)

    def read(self, size: int = -1, /) -> bytes:
        while not self._done and (size < 0 or len(self._buffer) < size):
            self._next_chunk()
        if size < 0:
            out, self._buffer = self._buffer, b""
        else:
            out, self._buffer = self._buffer[:size], self._buffer[size:]
        self._position += len(out)
        return out


def encrypt_stream(sink: BinaryIO, key: bytes) -> _EncryptingWriter:
    """Return a writer that encrypts into ``sink``; call ``finish()`` when done."""
    return _EncryptingWriter(sink, key)


def decrypt_stream(source: BinaryIO, key: bytes) -> _DecryptingReader:
    """Return a reader that yields the authenticated plaintext of ``source``."""
    return _DecryptingReader(source, key)


# --------------------------------------------------------------------------- archive


def _excluded(rel: Path, *, snapshot: bool) -> bool:
    parts = rel.parts
    if not parts or parts[0] != "data":
        return False
    if len(parts) >= 2 and parts[1] == "keys":
        return True
    return snapshot and len(parts) == 2 and parts[1] in _LIVE_DB


def _data_members(layout: ServerLayout, *, snapshot: bool) -> Iterator[tuple[Path, str]]:
    root = layout.root
    data = layout.data_dir
    if not data.is_dir():
        return
    for path in sorted(data.rglob("*")):
        rel = path.relative_to(root)
        if _excluded(rel, snapshot=snapshot):
            continue
        if path.name == SNAPSHOT_NAME and path.parent == data:
            if snapshot:
                yield path, "data/snoozehire.db"
            continue
        if path.is_file() and not path.is_symlink():
            yield path, rel.as_posix()


def create_backup(
    layout: ServerLayout, key: bytes, *, now: datetime, snapshot: bool = False
) -> Path:
    """Write an encrypted archive to ``backups/`` and return its path.

    With ``snapshot`` the live database files are skipped and the online snapshot at
    ``data/.backup-snapshot.db`` (made by the engine just before) is stored instead.
    """
    if snapshot and not (layout.data_dir / SNAPSHOT_NAME).is_file():
        msg = "the online database snapshot is missing"
        raise FileNotFoundError(msg)
    layout.backups_dir.mkdir(parents=True, exist_ok=True)
    target = layout.backups_dir / f"snoozehire-{timestamp(now)}{BACKUP_SUFFIX}"
    partial = target.with_suffix(".partial")
    manifest = json.dumps(
        {
            "format": 1,
            "created_at": now.isoformat(),
            "snoozehire_version": snoozehire.__version__,
            "online_snapshot": snapshot,
        },
        indent=2,
    ).encode("utf-8")
    try:
        with partial.open("wb") as sink:
            writer = encrypt_stream(sink, key)
            with tarfile.open(fileobj=writer, mode="w|gz") as tar:
                info = tarfile.TarInfo(MANIFEST)
                info.size = len(manifest)
                info.mtime = int(now.timestamp())
                tar.addfile(info, io.BytesIO(manifest))
                for name in _TOP_LEVEL:
                    path = layout.root / name
                    if path.is_file():
                        tar.add(path, arcname=name, recursive=False)
                for path, arcname in _data_members(layout, snapshot=snapshot):
                    tar.add(path, arcname=arcname, recursive=False)
            writer.finish()
        partial.replace(target)
    finally:
        partial.unlink(missing_ok=True)
        if snapshot:
            (layout.data_dir / SNAPSHOT_NAME).unlink(missing_ok=True)
    return target


def _open_tar(path: Path, key: bytes, use: Callable[[tarfile.TarFile], None]) -> None:
    with path.open("rb") as source:
        reader = decrypt_stream(source, key)
        try:
            with tarfile.open(fileobj=reader, mode="r|gz") as tar:
                use(tar)
            reader.read()  # authenticate everything after the tar end marker too
        except (tarfile.TarError, EOFError, OSError) as exc:
            msg = f"the archive content is not a valid backup: {exc}"
            raise BackupCorrupt(msg) from None


def verify_backup(path: Path, key: bytes) -> list[str]:
    """Authenticate the whole archive and return its member names."""
    names: list[str] = []

    def _walk(tar: tarfile.TarFile) -> None:
        for member in tar:
            names.append(member.name)

    _open_tar(path, key, _walk)
    if MANIFEST not in names:
        msg = "the archive has no manifest"
        raise BackupCorrupt(msg)
    return names


def read_manifest(path: Path, key: bytes) -> dict[str, object]:
    """Return the archive's manifest."""
    found: dict[str, object] = {}

    def _read(tar: tarfile.TarFile) -> None:
        for member in tar:
            if member.name == MANIFEST:
                handle = tar.extractfile(member)
                if handle is not None:
                    found.update(json.loads(handle.read().decode("utf-8")))

    _open_tar(path, key, _read)
    return found


def restore_backup(layout: ServerLayout, path: Path, key: bytes, *, now: datetime) -> Path:
    """Restore ``path`` into the install; return where the previous data was moved.

    The archive is authenticated completely before anything is touched. The current
    ``data/keys/`` is carried over (keys are never in archives). Stop the stack first.
    """
    verify_backup(path, key)
    stamp = timestamp(now)
    staging = layout.root / f".restore-{stamp}"
    staging.mkdir(parents=True, exist_ok=False)
    try:
        _open_tar(path, key, lambda tar: tar.extractall(staging, filter="data"))
        previous = layout.root / f"before-restore-{stamp}"
        previous.mkdir()
        if layout.data_dir.exists():
            layout.data_dir.replace(previous / "data")
        for name in _TOP_LEVEL:
            current = layout.root / name
            if current.exists():
                current.replace(previous / name)
        restored_data = staging / "data"
        if restored_data.exists():
            restored_data.replace(layout.data_dir)
        else:
            layout.data_dir.mkdir()
        old_keys = previous / "data" / "keys"
        if old_keys.is_dir():
            old_keys.replace(layout.data_dir / "keys")
        for name in _TOP_LEVEL:
            restored = staging / name
            if restored.exists():
                restored.replace(layout.root / name)
    finally:
        shutil.rmtree(staging, ignore_errors=True)
    return previous


def list_backups(layout: ServerLayout) -> list[BackupInfo]:
    """Backups in ``backups/``, oldest first."""
    if not layout.backups_dir.is_dir():
        return []
    paths = sorted(layout.backups_dir.glob(f"snoozehire-*{BACKUP_SUFFIX}"))
    return [BackupInfo(p, p.stat().st_size) for p in paths]


def prune_backups(layout: ServerLayout, keep: int) -> list[Path]:
    """Delete all but the newest ``keep`` backups; return what was deleted."""
    if keep < 1:
        msg = "keep at least one backup"
        raise ValueError(msg)
    backups = list_backups(layout)
    doomed = [b.path for b in backups[:-keep]]
    for path in doomed:
        path.unlink()
    return doomed
