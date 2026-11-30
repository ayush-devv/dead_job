"""Find and delete every secret of one member (PV4 erasure, SEC1).

A keychain cannot list its items, so the names come from every place that names one:
the well-known names (Claude token, Gmail app password, LinkedIn session, WhatsApp
token), the member's mail config, the portal-account table, the encrypted ``secrets``
table and the keychain store's own name index. Gather them **before** the database rows
are deleted: the portal-account rows are one of the sources.
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Protocol, runtime_checkable

from pydantic import ValidationError
from sqlalchemy import select

from snoozehire.contracts.config import SnoozeHireConfig
from snoozehire.contracts.connectors import SERVER_SECRETS_OWNER, SecretRef, SecretStore
from snoozehire.store.db import Database
from snoozehire.store.models import PortalAccountRow, SecretRow

from .names import CLAUDE_TOKEN, LINKEDIN_SESSION, MAIL_APP_PASSWORD, WHATSAPP_TOKEN

__all__ = ["NamedSecretStore", "delete_member_secrets", "member_secret_refs"]

WELL_KNOWN = (CLAUDE_TOKEN, MAIL_APP_PASSWORD, LINKEDIN_SESSION, WHATSAPP_TOKEN)


@runtime_checkable
class NamedSecretStore(Protocol):
    """A secret store that can list a member's secret names (never values)."""

    async def names(self, member_id: str) -> list[str]:
        """The names of the member's stored secrets."""
        ...


def _config_names(config: SnoozeHireConfig | None) -> list[str]:
    if config is None:
        return []
    mail = config.mail
    return [n for n in (mail.app_password_secret, mail.sender_app_password_secret) if n]


async def member_secret_refs(
    db: Database,
    member_id: str,
    store: SecretStore | None = None,
    *,
    config: SnoozeHireConfig | None = None,
    extra: Iterable[str] = (),
) -> list[SecretRef]:
    """Every secret reference ``member_id`` may have, from all sources (see the module
    docstring). Names that are not valid secret names are skipped. The server's own
    secrets (``SERVER_SECRETS_OWNER``) are never a member's."""
    if member_id == SERVER_SECRETS_OWNER:
        return []
    names: set[str] = {*WELL_KNOWN, *_config_names(config), *extra}
    async with db.session() as session:
        accounts = select(PortalAccountRow.password_secret).where(
            PortalAccountRow.member_id == member_id
        )
        names.update(str(n) for n in (await session.execute(accounts)).scalars())
        stored = select(SecretRow.name).where(SecretRow.member_id == member_id)
        names.update(str(n) for n in (await session.execute(stored)).scalars())
    if isinstance(store, NamedSecretStore):
        names.update(await store.names(member_id))
    refs: list[SecretRef] = []
    for name in sorted(names):
        try:
            refs.append(SecretRef(member_id=member_id, name=name))
        except ValidationError:
            continue
    return refs


async def delete_member_secrets(store: SecretStore, refs: Iterable[SecretRef]) -> list[str]:
    """Delete every secret in ``refs`` that is stored; returns the names deleted (never a
    value). Deleting one that is missing is not an error."""
    deleted: list[str] = []
    for ref in refs:
        stored = await store.exists(ref)
        await store.delete(ref)  # also when missing: drops a stale index entry
        if stored:
            deleted.append(ref.name)
    return deleted
