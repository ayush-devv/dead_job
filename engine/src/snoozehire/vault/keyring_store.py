"""The laptop secret store: the OS keychain via ``keyring`` (SEC1, BF4).

macOS Keychain, Windows Credential Manager or the Linux Secret Service. Each secret is
one keychain item under the service ``snoozehire`` with the account
``vault://<member>/<name>``.

Keychains cannot list their items, so the store also keeps one index item per member
(account ``vault-index://<member>``) holding the *names* of that member's secrets, never
a value. ``snoozehire store delete`` reads it to remove every secret of a member (PV4).
"""

from __future__ import annotations

import asyncio
import json
import logging

import keyring
import keyring.backend
from keyring.errors import KeyringError, PasswordDeleteError
from pydantic import SecretStr

from snoozehire.contracts.connectors import SecretRef
from snoozehire.contracts.errors import SecretUnavailable

__all__ = ["INDEX_PREFIX", "KEYRING_SERVICE", "KeyringSecretStore", "keyring_available"]

_log = logging.getLogger(__name__)

KEYRING_SERVICE = "snoozehire"
INDEX_PREFIX = "vault-index://"
"""Account prefix of the per-member index item (secret names only, PV4)."""


def keyring_available(backend: keyring.backend.KeyringBackend | None = None) -> bool:
    """True when a real keychain backend is usable (not the ``fail`` backend)."""
    active = backend or keyring.get_keyring()
    priority = getattr(active, "priority", 0)
    return isinstance(priority, int | float) and priority > 0


def _set_password(
    backend: keyring.backend.KeyringBackend, service: str, username: str, value: str
) -> None:
    backend.set_password(service, username, value)  # pyright: ignore[reportUnknownMemberType]


class KeyringSecretStore:
    """A :class:`~snoozehire.contracts.connectors.SecretStore` over the OS keychain.

    ``backend`` defaults to the active ``keyring`` backend; tests pass an in-memory one.
    """

    def __init__(
        self,
        backend: keyring.backend.KeyringBackend | None = None,
        *,
        service: str = KEYRING_SERVICE,
    ) -> None:
        self._backend = backend
        self._service = service

    def __repr__(self) -> str:
        return f"KeyringSecretStore(service={self._service!r})"

    def _kr(self) -> keyring.backend.KeyringBackend:
        return self._backend or keyring.get_keyring()

    async def get(self, ref: SecretRef) -> SecretStr:
        """Return the secret or raise :class:`SecretUnavailable`."""
        try:
            value = await asyncio.to_thread(self._kr().get_password, self._service, ref.uri)
        except KeyringError as exc:
            msg = f"the keychain refused to read {ref.uri} ({type(exc).__name__})"
            raise SecretUnavailable(msg) from None
        if value is None:
            msg = f"secret {ref.uri} is not stored"
            raise SecretUnavailable(msg)
        return SecretStr(value)

    async def put(self, ref: SecretRef, value: SecretStr) -> None:
        """Store or replace the secret, and list its name in the member's index."""
        try:
            await asyncio.to_thread(
                _set_password, self._kr(), self._service, ref.uri, value.get_secret_value()
            )
        except KeyringError as exc:
            msg = f"the keychain refused to store {ref.uri} ({type(exc).__name__})"
            raise SecretUnavailable(msg) from None
        await asyncio.to_thread(self._update_index, ref.member_id, add=ref.name)

    async def delete(self, ref: SecretRef) -> None:
        """Remove the secret and its index entry; deleting a missing secret is not an
        error (PV4)."""
        try:
            await asyncio.to_thread(self._kr().delete_password, self._service, ref.uri)
        except PasswordDeleteError:
            pass
        except KeyringError as exc:
            msg = f"the keychain refused to delete {ref.uri} ({type(exc).__name__})"
            raise SecretUnavailable(msg) from None
        await asyncio.to_thread(self._update_index, ref.member_id, remove=ref.name)

    async def names(self, member_id: str) -> list[str]:
        """The names (never the values) of the member's indexed secrets, sorted. Secrets
        stored before the index existed are not listed (PV4 erasure also tries the
        well-known names)."""
        return sorted(await asyncio.to_thread(self._read_index, member_id))

    def _index_account(self, member_id: str) -> str:
        return f"{INDEX_PREFIX}{member_id}"

    def _read_index(self, member_id: str) -> set[str]:
        try:
            raw = self._kr().get_password(self._service, self._index_account(member_id))
        except KeyringError:
            return set()
        if not raw:
            return set()
        try:
            loaded: object = json.loads(raw)
        except ValueError:
            return set()
        if not isinstance(loaded, list):
            return set()
        return {item for item in loaded if isinstance(item, str)}  # pyright: ignore[reportUnknownVariableType]

    def _update_index(self, member_id: str, *, add: str = "", remove: str = "") -> None:
        """Best effort: a keychain that refuses the index never fails the secret write
        itself; the erasure falls back to the well-known names."""
        names = self._read_index(member_id)
        updated = (names | {add}) - {remove} - {""}
        if updated == names:
            return
        account = self._index_account(member_id)
        try:
            if updated:
                _set_password(self._kr(), self._service, account, json.dumps(sorted(updated)))
            else:
                self._kr().delete_password(self._service, account)
        except (KeyringError, PasswordDeleteError) as exc:
            _log.warning("could not update the keychain index (%s)", type(exc).__name__)

    async def exists(self, ref: SecretRef) -> bool:
        """True when the secret is stored."""
        try:
            value = await asyncio.to_thread(self._kr().get_password, self._service, ref.uri)
        except KeyringError:
            return False
        return value is not None
