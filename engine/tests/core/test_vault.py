"""The vault: envelope encryption, keyring backend, isolation, no leaks (SEC1, TM2, TM3)."""

from __future__ import annotations

import base64
import os
import stat
import uuid
from pathlib import Path

import pytest
from keyring.backends import fail
from keyring.errors import KeyringError
from pydantic import SecretStr
from sqlalchemy import select

from snoozehire.contracts.config import RunMode
from snoozehire.contracts.connectors import SecretRef, SecretStore
from snoozehire.contracts.errors import SecretUnavailable
from snoozehire.store.db import Database
from snoozehire.store.models import SecretRow
from snoozehire.vault import (
    EncryptedSecretStore,
    KeyEncryptionKey,
    KeyringSecretStore,
    claude_token,
    keyring_available,
    open_secret_store,
    portal_password,
    secret_ref,
)
from tests.core.conftest import MemoryKeyring

PLAIN = "asha-app-password-7f3c9e"
POSIX = pytest.mark.skipif(os.name == "nt", reason="POSIX file permissions")


@pytest.fixture
def kek(tmp_path: Path) -> KeyEncryptionKey:
    return KeyEncryptionKey.create(tmp_path / "keys" / "kek.key")


@pytest.fixture
def vault(db: Database, kek: KeyEncryptionKey) -> EncryptedSecretStore:
    return EncryptedSecretStore(db, kek)


# --------------------------------------------------------------------------- key file


@POSIX
def test_key_file_is_private_and_round_trips(tmp_path: Path) -> None:
    path = tmp_path / "keys" / "kek.key"
    created = KeyEncryptionKey.create(path)
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
    assert KeyEncryptionKey.load(path).key_id == created.key_id
    assert KeyEncryptionKey.load_or_create(path).key_id == created.key_id
    with pytest.raises(FileExistsError):
        KeyEncryptionKey.create(path)  # never overwrites a key


@POSIX
def test_readable_key_file_is_refused(tmp_path: Path) -> None:
    path = tmp_path / "kek.key"
    KeyEncryptionKey.create(path)
    path.chmod(0o644)
    with pytest.raises(SecretUnavailable, match="chmod 600"):
        KeyEncryptionKey.load(path)


def test_bad_key_files_are_refused(tmp_path: Path) -> None:
    with pytest.raises(SecretUnavailable, match="not found"):
        KeyEncryptionKey.load(tmp_path / "missing.key")
    garbage = tmp_path / "garbage.key"
    garbage.write_text("not base64 !!")
    garbage.chmod(0o600)
    with pytest.raises(SecretUnavailable, match="not a valid"):
        KeyEncryptionKey.load(garbage)
    short = tmp_path / "short.key"
    short.write_bytes(base64.b64encode(b"short"))
    short.chmod(0o600)
    with pytest.raises(SecretUnavailable, match="32 bytes"):
        KeyEncryptionKey.load(short)


def test_key_repr_hides_the_key(tmp_path: Path) -> None:
    path = tmp_path / "kek.key"
    kek = KeyEncryptionKey.create(path)
    encoded = path.read_text().strip()
    assert encoded not in repr(kek)
    assert kek.key_id in repr(kek)


# --------------------------------------------------------------------------- encrypted store


async def test_put_get_exists_delete(vault: EncryptedSecretStore, member_id: str) -> None:
    assert isinstance(vault, SecretStore)
    ref = secret_ref(member_id, "mail/app_password")
    assert not await vault.exists(ref)
    await vault.put(ref, SecretStr(PLAIN))
    assert await vault.exists(ref)
    assert (await vault.get(ref)).get_secret_value() == PLAIN
    await vault.put(ref, SecretStr("replaced"))
    assert (await vault.get(ref)).get_secret_value() == "replaced"
    assert await vault.names(member_id) == ["mail/app_password"]
    await vault.delete(ref)
    await vault.delete(ref)  # deleting twice is fine
    with pytest.raises(SecretUnavailable, match="not stored"):
        await vault.get(ref)


async def test_only_ciphertext_reaches_the_database(
    vault: EncryptedSecretStore, db: Database, sqlite_path: Path, member_id: str
) -> None:
    await vault.put(secret_ref(member_id, "mail/app_password"), SecretStr(PLAIN))
    await db.dispose()  # checkpoint the WAL into the main file
    raw = b"".join(p.read_bytes() for p in sqlite_path.parent.glob(f"{sqlite_path.name}*"))
    assert PLAIN.encode() not in raw
    assert base64.b64encode(PLAIN.encode()) not in raw


async def test_members_cannot_read_each_other(vault: EncryptedSecretStore, member_id: str) -> None:
    await vault.put(secret_ref(member_id, "claude/token"), SecretStr(PLAIN))
    await vault.put(secret_ref("bob", "claude/token"), SecretStr("bob-token"))
    assert (await vault.get(secret_ref("bob", "claude/token"))).get_secret_value() == "bob-token"
    with pytest.raises(SecretUnavailable):
        await vault.get(secret_ref("carol", "claude/token"))


async def test_ciphertext_copied_to_another_member_or_name_fails(
    vault: EncryptedSecretStore, db: Database, member_id: str
) -> None:
    """The AAD binds each ciphertext to its member and name (TM2, TM9)."""
    await vault.put(secret_ref(member_id, "claude/token"), SecretStr(PLAIN))
    await vault.put(secret_ref("bob", "claude/token"), SecretStr("bob-token"))
    async with db.transaction() as session:
        asha_row = (
            await session.execute(select(SecretRow).where(SecretRow.member_id == member_id))
        ).scalar_one()
        bob_row = (
            await session.execute(select(SecretRow).where(SecretRow.member_id == "bob"))
        ).scalar_one()
        bob_row.ciphertext, bob_row.nonce = asha_row.ciphertext, asha_row.nonce
        session.add(
            SecretRow(
                member_id=member_id,
                name="mail/app_password",
                ciphertext=asha_row.ciphertext,
                nonce=asha_row.nonce,
            )
        )
    with pytest.raises(SecretUnavailable, match="cannot decrypt") as exc:
        await vault.get(secret_ref("bob", "claude/token"))
    assert PLAIN not in str(exc.value)
    with pytest.raises(SecretUnavailable, match="cannot decrypt"):
        await vault.get(secret_ref(member_id, "mail/app_password"))


async def test_wrong_key_encryption_key_is_detected(
    db: Database, vault: EncryptedSecretStore, member_id: str
) -> None:
    ref = secret_ref(member_id, "claude/token")
    await vault.put(ref, SecretStr(PLAIN))
    other = EncryptedSecretStore(db, KeyEncryptionKey.generate())
    with pytest.raises(SecretUnavailable, match="wrapped by key"):
        await other.get(ref)


async def test_rotate_kek_keeps_secrets(
    db: Database, vault: EncryptedSecretStore, kek: KeyEncryptionKey, member_id: str
) -> None:
    ref = secret_ref(member_id, "claude/token")
    await vault.put(ref, SecretStr(PLAIN))
    await vault.put(secret_ref("bob", "claude/token"), SecretStr("bob-token"))
    new_kek = KeyEncryptionKey.generate()
    assert await vault.rotate_kek(new_kek) == 2
    assert (await EncryptedSecretStore(db, new_kek).get(ref)).get_secret_value() == PLAIN
    with pytest.raises(SecretUnavailable):
        await EncryptedSecretStore(db, kek).get(ref)


async def test_forget_member_removes_everything(
    vault: EncryptedSecretStore, member_id: str
) -> None:
    await vault.put(secret_ref(member_id, "claude/token"), SecretStr(PLAIN))
    await vault.forget_member(member_id)
    assert await vault.names(member_id) == []
    with pytest.raises(SecretUnavailable):
        await vault.get(secret_ref(member_id, "claude/token"))


def test_store_repr_has_no_secrets(vault: EncryptedSecretStore) -> None:
    assert "EncryptedSecretStore" in repr(vault)
    assert "password" not in repr(vault).lower()


# --------------------------------------------------------------------------- keyring store


class _BrokenKeyring(MemoryKeyring):
    def get_password(self, service: str, username: str) -> str | None:
        raise KeyringError(PLAIN)  # a backend error that happens to echo data


async def test_keyring_store_round_trip(memory_keyring: MemoryKeyring, member_id: str) -> None:
    store = KeyringSecretStore()
    assert isinstance(store, SecretStore)
    ref = claude_token(member_id)
    assert not await store.exists(ref)
    await store.put(ref, SecretStr(PLAIN))
    assert memory_keyring.store == {
        ("snoozehire", "vault://asha/claude/token"): PLAIN,
        # The per-member index holds names only, never a value (PV4 erasure).
        ("snoozehire", "vault-index://asha"): '["claude/token"]',
    }
    assert await store.names(member_id) == ["claude/token"]
    assert (await store.get(ref)).get_secret_value() == PLAIN
    assert await store.exists(ref)
    await store.delete(ref)
    assert memory_keyring.store == {}
    assert await store.names(member_id) == []
    await store.delete(ref)
    with pytest.raises(SecretUnavailable, match="not stored"):
        await store.get(ref)


async def test_keyring_errors_never_leak_values(member_id: str) -> None:
    store = KeyringSecretStore(_BrokenKeyring())
    with pytest.raises(SecretUnavailable) as exc:
        await store.get(claude_token(member_id))
    assert PLAIN not in str(exc.value)
    assert not await store.exists(claude_token(member_id))


def test_keyring_detection(memory_keyring: MemoryKeyring) -> None:
    assert keyring_available(memory_keyring)
    assert not keyring_available(fail.Keyring())


def test_open_secret_store_per_mode(
    memory_keyring: MemoryKeyring, db: Database, tmp_path: Path
) -> None:
    del memory_keyring
    kek_file = tmp_path / "keys" / "kek.key"
    laptop = open_secret_store(RunMode.LAPTOP, db=None, kek_file=kek_file)
    assert isinstance(laptop, KeyringSecretStore)
    assert not kek_file.exists()
    server = open_secret_store(RunMode.SERVER, db=db, kek_file=kek_file)
    assert isinstance(server, EncryptedSecretStore)
    assert kek_file.exists()
    headless = open_secret_store(RunMode.LAPTOP, db=db, kek_file=kek_file, use_keyring=False)
    assert isinstance(headless, EncryptedSecretStore)
    with pytest.raises(ValueError, match="needs a database"):
        open_secret_store(RunMode.SERVER, db=None, kek_file=kek_file)


# --------------------------------------------------------------------------- names


def test_well_known_names(member_id: str) -> None:
    assert claude_token(member_id) == SecretRef(member_id=member_id, name="claude/token")
    ref = portal_password(member_id, "Careers.Example.COM:443")
    assert ref.name == "portal/careers.example.com/password"
    assert ref.uri == "vault://asha/portal/careers.example.com/password"
    with pytest.raises(ValueError, match="host"):
        portal_password(member_id, "evil/../path")


# --------------------------------------------------------------------------- live


@pytest.mark.live
async def test_real_os_keychain_round_trip() -> None:
    """Live only: stores and removes one throwaway item in the real OS keychain."""
    store = KeyringSecretStore(service="snoozehire-live-test")
    ref = secret_ref("live-test", f"check/{uuid.uuid4().hex}")
    await store.put(ref, SecretStr("throwaway"))
    try:
        assert (await store.get(ref)).get_secret_value() == "throwaway"
    finally:
        await store.delete(ref)
    assert not await store.exists(ref)
