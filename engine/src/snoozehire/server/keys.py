"""Key and token files for the team server (SEC1, TM9, ADR-0007 control 3).

* The **key-encryption key** (KEK) protects every member's data key. Its file format
  matches the vault's loader: base64 of 32 random bytes plus a newline, mode ``0600``
  in a ``0700`` directory, at ``<data_dir>/keys/kek.key``. It is never overwritten and
  never included in backups; ``snoozehire server export-keys`` copies it for an
  offline backup.
* The **backup key** encrypts backup archives (same format, kept in ``secrets/``).
* A **supervisor token** per member authenticates the engine to that member's worker
  supervisor. Each worker sees only its own token file.
* A **VNC password** per member (defence in depth for the noVNC sign-in view).

Nothing here ever prints or logs a key or token; only fingerprints.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import os
import secrets
import stat
import string
from pathlib import Path

from snoozehire.contracts.errors import SecretUnavailable

__all__ = [
    "KEY_BYTES",
    "create_key_file",
    "create_text_secret",
    "ensure_private_dir",
    "key_fingerprint",
    "load_key_file",
    "new_supervisor_token",
    "new_vnc_password",
    "read_text_secret",
    "write_private_file",
]

KEY_BYTES = 32
_POSIX = os.name != "nt"


def ensure_private_dir(path: Path) -> Path:
    """Create ``path`` (and parents) and restrict it to the owner (``0700`` on POSIX)."""
    path.mkdir(parents=True, exist_ok=True)
    if _POSIX:
        path.chmod(0o700)
    return path


def write_private_file(path: Path, data: bytes, *, overwrite: bool = False) -> Path:
    """Write ``data`` to ``path`` with mode ``0600`` in a private directory.

    Without ``overwrite`` an existing file is never replaced (raises
    :class:`FileExistsError`), so a re-run of ``install`` can't destroy a key.
    """
    ensure_private_dir(path.parent)
    flags = os.O_WRONLY | os.O_CREAT | getattr(os, "O_BINARY", 0)
    flags |= os.O_TRUNC if overwrite else os.O_EXCL
    fd = os.open(path, flags, 0o600)
    with os.fdopen(fd, "wb") as handle:
        handle.write(data)
    if _POSIX:
        path.chmod(0o600)
    return path


def key_fingerprint(key: bytes) -> str:
    """A short ID for a key that does not reveal it (same scheme as the vault)."""
    return hashlib.sha256(b"snoozehire-kek-id\x00" + key).hexdigest()[:16]


def create_key_file(path: Path) -> str:
    """Create a new random 32-byte key file; return its fingerprint. Never overwrites."""
    key = secrets.token_bytes(KEY_BYTES)
    write_private_file(path, base64.b64encode(key) + b"\n")
    return key_fingerprint(key)


def _check_private(path: Path) -> None:
    if _POSIX and path.stat().st_mode & (stat.S_IRWXG | stat.S_IRWXO):
        msg = f"{path} is readable by other users; run: chmod 600 {path}"
        raise SecretUnavailable(msg)


def load_key_file(path: Path) -> bytes:
    """Load a key file written by :func:`create_key_file` (POSIX: must be ``0600``)."""
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        msg = f"key file not found: {path}"
        raise SecretUnavailable(msg) from None
    _check_private(path)
    try:
        key = base64.b64decode(raw.strip(), validate=True)
    except (binascii.Error, ValueError):
        msg = f"{path} is not a valid SnoozeHire key file"
        raise SecretUnavailable(msg) from None
    if len(key) != KEY_BYTES:
        msg = f"{path} does not hold a {KEY_BYTES}-byte key"
        raise SecretUnavailable(msg)
    return key


def new_supervisor_token() -> str:
    """A fresh bearer token for one member's worker supervisor (256 bits)."""
    return secrets.token_urlsafe(32)


def new_vnc_password() -> str:
    """A random 8-character VNC password (VNC authentication uses at most 8)."""
    alphabet = string.ascii_letters + string.digits
    return "".join(secrets.choice(alphabet) for _ in range(8))


def create_text_secret(path: Path, value: str, *, overwrite: bool = False) -> Path:
    """Store a one-line text secret (token, password) in a ``0600`` file."""
    if not value or "\n" in value or "\r" in value:
        msg = "a text secret must be a single non-empty line"
        raise ValueError(msg)
    return write_private_file(path, value.encode("utf-8") + b"\n", overwrite=overwrite)


def read_text_secret(path: Path) -> str:
    """Read a one-line text secret written by :func:`create_text_secret`."""
    try:
        value = path.read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        msg = f"secret file not found: {path}"
        raise SecretUnavailable(msg) from None
    _check_private(path)
    if not value:
        msg = f"secret file {path} is empty"
        raise SecretUnavailable(msg)
    return value
