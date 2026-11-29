"""The laptop secret store: the OS keychain via ``keyring`` (SEC1, BF4).

macOS Keychain, Windows Credential Manager or the Linux Secret Service. Each secret is
one keychain item under the service ``snoozehire`` with the account
``vault://<member>/<name>``.
"""

from __future__ import annotations

import asyncio

import keyring
import keyring.backend
from keyring.errors import KeyringError, PasswordDeleteError
from pydantic import SecretStr

from snoozehire.contracts.connectors import SecretRef
from snoozehire.contracts.errors import SecretUnavailable

__all__ = ["KEYRING_SERVICE", "KeyringSecretStore", "keyring_available"]

KEYRING_SERVICE = "snoozehire"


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
        """Store or replace the secret."""
        try:
            await asyncio.to_thread(
                _set_password, self._kr(), self._service, ref.uri, value.get_secret_value()
            )
        except KeyringError as exc:
            msg = f"the keychain refused to store {ref.uri} ({type(exc).__name__})"
            raise SecretUnavailable(msg) from None

    async def delete(self, ref: SecretRef) -> None:
        """Remove the secret; deleting a missing secret is not an error (PV4)."""
        try:
            await asyncio.to_thread(self._kr().delete_password, self._service, ref.uri)
        except PasswordDeleteError:
            return
        except KeyringError as exc:
            msg = f"the keychain refused to delete {ref.uri} ({type(exc).__name__})"
            raise SecretUnavailable(msg) from None

    async def exists(self, ref: SecretRef) -> bool:
        """True when the secret is stored."""
        try:
            value = await asyncio.to_thread(self._kr().get_password, self._service, ref.uri)
        except KeyringError:
            return False
        return value is not None
