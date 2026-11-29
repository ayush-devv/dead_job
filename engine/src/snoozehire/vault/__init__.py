"""Envelope-encryption secret store and keyring backend (SEC1, TM3, ADR-0007).

* :class:`EncryptedSecretStore`: team server; a key-encryption key file protects
  per-member data keys that encrypt each secret (AES-256-GCM).
* :class:`KeyringSecretStore`: laptops; the OS keychain.
* :func:`open_secret_store`: picks the right one for the run mode.

Secrets are :class:`pydantic.SecretStr` end to end: they never appear in ``repr``, logs,
errors, the audit log or model prompts.

Owned by the core module (docs/build/BUILD_BRIEF.md section 4).
"""

from __future__ import annotations

from pathlib import Path

from snoozehire.contracts.config import RunMode
from snoozehire.contracts.connectors import SecretStore
from snoozehire.store.db import Database

from .crypto import KeyEncryptionKey
from .encrypted import EncryptedSecretStore
from .keyring_store import KEYRING_SERVICE, KeyringSecretStore, keyring_available
from .names import (
    CLAUDE_TOKEN,
    LINKEDIN_SESSION,
    MAIL_APP_PASSWORD,
    WHATSAPP_TOKEN,
    claude_token,
    portal_password,
    secret_ref,
)

__all__ = [
    "CLAUDE_TOKEN",
    "KEYRING_SERVICE",
    "LINKEDIN_SESSION",
    "MAIL_APP_PASSWORD",
    "WHATSAPP_TOKEN",
    "EncryptedSecretStore",
    "KeyEncryptionKey",
    "KeyringSecretStore",
    "claude_token",
    "keyring_available",
    "open_secret_store",
    "portal_password",
    "secret_ref",
]


def open_secret_store(
    mode: RunMode, *, db: Database | None, kek_file: Path, use_keyring: bool | None = None
) -> SecretStore:
    """Return the secret store for ``mode`` (SEC1).

    Laptops use the OS keychain when one is available (``use_keyring`` None = detect);
    servers, and laptops without a keychain (e.g. headless Linux), use the encrypted
    database store with the key file at ``kek_file`` (created on first use, mode 0600).
    """
    if use_keyring is None:
        use_keyring = mode is RunMode.LAPTOP and keyring_available()
    if use_keyring:
        return KeyringSecretStore()
    if db is None:
        msg = "the encrypted secret store needs a database"
        raise ValueError(msg)
    return EncryptedSecretStore(db, KeyEncryptionKey.load_or_create(kek_file))
