"""Portal accounts on the engine: the account lookup every gated session uses when it
types a credential (BF4, B3, B5, SEC1).

:class:`EngineAccounts` is the browser's :class:`~snoozehire.browser.services.AccountLookup`:

* **existing accounts (B5):** the member's own accounts from the durable per-portal
  table (:class:`~snoozehire.vault.accounts.PortalAccountBook`), added with
  ``snoozehire vault account add`` or on the console's settings page; the password is
  read from the vault by the session itself and typed by the engine, never by a model;
* **account creation (B3, opt-in):** when the member has no account for the host and
  switched on ``autonomy.account_creation``, one is created through the policy layer
  (autonomy switch, ``account_creations_per_day`` cap, one idempotency key per host)
  with a generated password in the vault and the member's own e-mail address, and
  stored in the same table before the creation counts as done, so the next job on the
  portal uses it. It is stored as **not confirmed** until the site confirms it (a code
  the site sent to the member's mailbox was entered, or an application through it was
  confirmed); until then each run is told to create it with these details, not to sign
  in. Keeping the password (rather than a new one each time) means a site that did
  create the account after all is never locked out.

Whether the engine may type a credential at all is the ``portal_sign_in`` autonomy
switch, checked by the session on every ``fill_credential``.
"""

from __future__ import annotations

from snoozehire.browser.services import VaultAccountService
from snoozehire.contracts.config import ConfigProvider, SnoozeHireConfig
from snoozehire.contracts.connectors import PortalAccount, SecretStore
from snoozehire.contracts.errors import ConfigError
from snoozehire.contracts.policy import PolicyService
from snoozehire.contracts.resume import ProfileSource
from snoozehire.vault.accounts import PortalAccountBook, account_host

__all__ = ["EngineAccounts"]


class EngineAccounts:
    """Stored portal accounts, else an opt-in new one (see the module docstring)."""

    def __init__(
        self,
        book: PortalAccountBook,
        *,
        secrets: SecretStore,
        policy: PolicyService,
        configs: ConfigProvider,
        profiles: ProfileSource | None = None,
    ) -> None:
        self._book = book
        self._secrets = secrets
        self._policy = policy
        self._configs = configs
        self._profiles = profiles

    @property
    def book(self) -> PortalAccountBook:
        """The account table the CLI and the console edit."""
        return self._book

    async def account_for(self, member_id: str, host: str) -> PortalAccount | None:
        """The member's account for ``host`` (or a parent domain); with account
        creation switched on, a new one when there is none (B3)."""
        found = await self._book.find(member_id, host)
        if found is not None:
            return found
        return await self._create(member_id, host)

    async def find(self, member_id: str, host: str) -> PortalAccount | None:
        """The stored account for ``host`` (or a parent domain); never creates one."""
        return await self._book.find(member_id, host)

    async def sign_up_email(self, member_id: str) -> str | None:
        """The address a new account would sign up with (an e-mail field filled without
        making an account, B3)."""
        try:
            config = self._configs.get(member_id)
        except ConfigError:
            return None
        return await self._email(member_id, config)

    async def confirm(self, member_id: str, host: str) -> bool:
        """The site confirmed the engine-made account kept under ``host`` (B3)."""
        return await self._book.confirm(member_id, host)

    async def _create(self, member_id: str, host: str) -> PortalAccount | None:
        try:
            config = self._configs.get(member_id)
        except ConfigError:
            return None
        if not config.autonomy.account_creation:
            return None  # B3 is opt-in: never ask the policy layer while it is off
        try:
            clean = account_host(host)
        except ValueError:
            return None
        email = await self._email(member_id, config)
        if email is None:
            return None
        creator = VaultAccountService(
            self._secrets, self._policy, email=email, persist=self._book.save
        )
        # No account is stored for this host (account_for looked first): one the member
        # removed may be made again under a fresh key.
        return await creator.create(member_id, clean, recreate=True)

    async def _email(self, member_id: str, config: SnoozeHireConfig) -> str | None:
        """The address a new account signs up with: the member's mailbox (so the
        portal's verification mail can be read, BF4), else the profile's."""
        if config.mail.address is not None:
            return str(config.mail.address)
        if self._profiles is None:
            return None
        profile = await self._profiles.latest(member_id)
        return str(profile.contact.email) if profile is not None else None
