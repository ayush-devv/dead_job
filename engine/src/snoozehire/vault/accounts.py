"""The per-portal account table: host -> account in the database, the password in the
vault (BF4, B3, B5, SEC1).

:class:`PortalAccountBook` is what ``snoozehire vault account ...`` and the console's
settings page use to add, list and remove a member's existing portal accounts, and what
the engine's account lookup reads when a gated session types a credential
(``fill_credential``). Passwords go straight into the vault and are never returned,
printed or logged; a listing shows hosts, user names and e-mail addresses only.
"""

from __future__ import annotations

from urllib.parse import urlsplit

from pydantic import SecretStr

from snoozehire.contracts.connectors import PortalAccount, SecretStore
from snoozehire.store.db import Database
from snoozehire.store.repositories import PortalAccountRepository

from .names import clean_host, portal_authenticator, portal_password
from .totp import dumps, parse_setup_key

__all__ = ["PortalAccountBook", "account_host", "host_covers"]


def account_host(value: str) -> str:
    """The host an account is kept under: ``value`` lower-cased, without a scheme, path
    or port, so a pasted sign-in URL works too. Raises ValueError for anything that is
    not a host name."""
    text = value.strip()
    if "://" in text:
        text = urlsplit(text).hostname or ""
    return clean_host(text.split("/", 1)[0])


def host_covers(kept: str, host: str) -> bool:
    """True when an account kept for host ``kept`` serves ``host``: the same host or
    one of its subdomains (an account for ``myworkday.com`` serves every tenant)."""
    host, kept = host.lower().rstrip("."), kept.lower().rstrip(".")
    return host == kept or host.endswith("." + kept)


class PortalAccountBook:
    """Add, find, list and remove a member's portal accounts (BF4, B5)."""

    def __init__(self, db: Database, secrets: SecretStore) -> None:
        self._db = db
        self._secrets = secrets

    def _repo(self, member_id: str) -> PortalAccountRepository:
        return PortalAccountRepository(self._db, member_id)

    async def add(
        self,
        member_id: str,
        host: str,
        *,
        password: SecretStr,
        email: str | None = None,
        username: str | None = None,
    ) -> PortalAccount:
        """Store an existing account: the password in the vault, the rest in the table.
        Replaces the member's account on the same host."""
        clean = account_host(host)
        if not password.get_secret_value():
            msg = "the password is empty"
            raise ValueError(msg)
        if not (email or username):
            msg = "give the account's e-mail address or user name"
            raise ValueError(msg)
        ref = portal_password(member_id, clean)
        account = PortalAccount(
            member_id=member_id,
            host=clean,
            username=username or None,
            email=email or None,
            password_ref=ref,
        )
        await self._secrets.put(ref, password)
        return await self.save(account)

    async def save(self, account: PortalAccount) -> PortalAccount:
        """Write the account row (the password must already be in the vault)."""
        return await self._repo(account.member_id).save(account)

    async def list(self, member_id: str) -> list[PortalAccount]:
        """The member's accounts, by host (no passwords: only vault references)."""
        return await self._repo(member_id).list()

    async def find(self, member_id: str, host: str) -> PortalAccount | None:
        """The member's account serving ``host``: its own, else the closest parent
        domain's."""
        matches = [a for a in await self.list(member_id) if host_covers(a.host, host)]
        return max(matches, key=lambda a: len(a.host), default=None)

    async def confirm(self, member_id: str, host: str) -> bool:
        """Mark the account kept under ``host`` as confirmed by its site (B3); False when
        there is none or it already was."""
        repo = self._repo(member_id)
        account = await repo.get(account_host(host))
        if account is None or account.confirmed:
            return False
        await repo.save(account.model_copy(update={"confirmed": True}))
        return True

    async def remove(self, member_id: str, host: str) -> bool:
        """Delete the password (and any authenticator key) of the account on ``host``,
        then forget the account; False when there was none. A vault that refuses the
        delete raises and keeps the account listed, so the member can try again (PV4)."""
        clean = account_host(host)
        repo = self._repo(member_id)
        account = await repo.get(clean)
        if account is None:
            return False
        await self.remove_authenticator(member_id, clean)
        await self._secrets.delete(account.password_ref)
        await repo.delete(clean)
        return True

    async def set_authenticator(self, member_id: str, host: str, setup_key: str) -> None:
        """Keep the authenticator setup key of the member's account on ``host`` (opt-in):
        the engine then types that account's authenticator codes. Raises ValueError
        (without the key) for an unknown account or a key that does not parse."""
        clean = account_host(host)
        if await self._repo(member_id).get(clean) is None:
            msg = f"there is no portal account for {clean}"
            raise ValueError(msg)
        key = parse_setup_key(setup_key)
        await self._secrets.put(portal_authenticator(member_id, clean), SecretStr(dumps(key)))

    async def has_authenticator(self, member_id: str, host: str) -> bool:
        """True when an authenticator key is kept for the account on ``host``."""
        return await self._secrets.exists(portal_authenticator(member_id, account_host(host)))

    async def remove_authenticator(self, member_id: str, host: str) -> bool:
        """Delete the authenticator key of the account on ``host``; False when none."""
        ref = portal_authenticator(member_id, account_host(host))
        if not await self._secrets.exists(ref):
            return False
        await self._secrets.delete(ref)
        return True
