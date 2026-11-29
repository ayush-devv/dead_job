"""Envelope encryption primitives (ADR-0007 control 3, SEC1).

* A **key-encryption key** (KEK): 32 random bytes in a file only the engine can read
  (mode ``0600``), backed up offline and separately from the database.
* A **data key** per member, wrapped by the KEK with AES-256-GCM.
* Each secret is encrypted with the member's data key (AES-256-GCM, random 96-bit
  nonce). The associated data binds the ciphertext to its member and secret name, so
  a row copied to another member or renamed fails to decrypt (TM2, TM9).

Error messages never contain key material or secret values.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import os
import secrets
import stat
from dataclasses import dataclass
from pathlib import Path

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from snoozehire.contracts.errors import SecretUnavailable

__all__ = [
    "KEY_BYTES",
    "NONCE_BYTES",
    "KeyEncryptionKey",
    "WrappedKey",
    "decrypt_secret",
    "encrypt_secret",
    "new_data_key",
]

KEY_BYTES = 32
NONCE_BYTES = 12
_DEK_AAD = "snoozehire/dek/v1/{member}"
_SECRET_AAD = "snoozehire/secret/v1/{member}/{name}"  # noqa: S105 - AAD label, not a secret


class KeyEncryptionKey:
    """The server's key-encryption key. ``repr`` never shows the key."""

    __slots__ = ("_key", "_path")

    def __init__(self, key: bytes, *, path: Path | None = None) -> None:
        if len(key) != KEY_BYTES:
            msg = f"a key-encryption key must be {KEY_BYTES} bytes"
            raise SecretUnavailable(msg)
        self._key = key
        self._path = path

    def __repr__(self) -> str:
        where = f" from {self._path}" if self._path else ""
        return f"KeyEncryptionKey(id={self.key_id}{where})"

    @property
    def key_id(self) -> str:
        """A short fingerprint that identifies the key without revealing it."""
        return hashlib.sha256(b"snoozehire-kek-id\x00" + self._key).hexdigest()[:16]

    @property
    def path(self) -> Path | None:
        """The file the key came from, if any."""
        return self._path

    @classmethod
    def generate(cls) -> KeyEncryptionKey:
        """A fresh random key (not saved)."""
        return cls(secrets.token_bytes(KEY_BYTES))

    @classmethod
    def create(cls, path: Path) -> KeyEncryptionKey:
        """Create a new key file at ``path`` with mode ``0600``; never overwrite one."""
        path.parent.mkdir(parents=True, exist_ok=True)
        if os.name != "nt":
            path.parent.chmod(0o700)
        key = secrets.token_bytes(KEY_BYTES)
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
        fd = os.open(path, flags, 0o600)
        with os.fdopen(fd, "wb") as handle:
            handle.write(base64.b64encode(key) + b"\n")
        return cls(key, path=path)

    @classmethod
    def load(cls, path: Path) -> KeyEncryptionKey:
        """Load the key file; refuse one that other users can read (POSIX only)."""
        try:
            mode = path.stat().st_mode
            raw = path.read_bytes()
        except FileNotFoundError:
            msg = f"key-encryption key file not found: {path}"
            raise SecretUnavailable(msg) from None
        except OSError as exc:
            msg = f"cannot read the key-encryption key file {path}: {exc.strerror}"
            raise SecretUnavailable(msg) from None
        if os.name != "nt" and mode & (stat.S_IRWXG | stat.S_IRWXO):
            msg = f"key file {path} is readable by other users; run: chmod 600 {path}"
            raise SecretUnavailable(msg)
        try:
            key = base64.b64decode(raw.strip(), validate=True)
        except (binascii.Error, ValueError):
            msg = f"key file {path} is not a valid SnoozeHire key"
            raise SecretUnavailable(msg) from None
        return cls(key, path=path)

    @classmethod
    def load_or_create(cls, path: Path) -> KeyEncryptionKey:
        """Load ``path`` or create it on first use."""
        if path.exists():
            return cls.load(path)
        try:
            return cls.create(path)
        except FileExistsError:  # another process created it first
            return cls.load(path)

    def wrap(self, member_id: str, data_key: bytes) -> WrappedKey:
        """Encrypt ``data_key`` for ``member_id`` under this key."""
        nonce = secrets.token_bytes(NONCE_BYTES)
        aad = _DEK_AAD.format(member=member_id).encode("utf-8")
        return WrappedKey(AESGCM(self._key).encrypt(nonce, data_key, aad), nonce, self.key_id)

    def unwrap(self, member_id: str, wrapped: WrappedKey) -> bytes:
        """Decrypt a member's data key; a wrong key or member raises SecretUnavailable."""
        if wrapped.kek_id != self.key_id:
            msg = (
                f"the data key of member {member_id!r} was wrapped by key {wrapped.kek_id}, "
                f"but key {self.key_id} is loaded"
            )
            raise SecretUnavailable(msg)
        aad = _DEK_AAD.format(member=member_id).encode("utf-8")
        try:
            return AESGCM(self._key).decrypt(wrapped.nonce, wrapped.ciphertext, aad)
        except InvalidTag:
            msg = f"cannot unwrap the data key of member {member_id!r}"
            raise SecretUnavailable(msg) from None


@dataclass(frozen=True, slots=True)
class WrappedKey:
    """A member data key encrypted under a KEK."""

    ciphertext: bytes
    nonce: bytes
    kek_id: str

    def __repr__(self) -> str:
        return f"WrappedKey(kek_id={self.kek_id})"


def new_data_key() -> bytes:
    """A fresh random 256-bit data key."""
    return secrets.token_bytes(KEY_BYTES)


def encrypt_secret(data_key: bytes, member_id: str, name: str, value: str) -> tuple[bytes, bytes]:
    """Encrypt ``value``; returns ``(ciphertext, nonce)``."""
    nonce = secrets.token_bytes(NONCE_BYTES)
    aad = _SECRET_AAD.format(member=member_id, name=name).encode("utf-8")
    return AESGCM(data_key).encrypt(nonce, value.encode("utf-8"), aad), nonce


def decrypt_secret(
    data_key: bytes, member_id: str, name: str, ciphertext: bytes, nonce: bytes
) -> str:
    """Decrypt a secret bound to ``member_id`` and ``name``."""
    aad = _SECRET_AAD.format(member=member_id, name=name).encode("utf-8")
    try:
        return AESGCM(data_key).decrypt(nonce, ciphertext, aad).decode("utf-8")
    except InvalidTag:
        msg = f"cannot decrypt secret vault://{member_id}/{name}"
        raise SecretUnavailable(msg) from None
