"""Registered WhatsApp numbers, read from each member's config (E6, ADR-0008).

A number belongs to a member only when exactly one member registered it and that member
is active. An ambiguous number is treated as unregistered, so ``stop`` from a shared
phone never silently acts for just one of the members; the setup wizard refuses a
number another member already holds.
"""

from __future__ import annotations

from snoozehire.contracts._base import MemberId
from snoozehire.notify.whatsapp import normalize_number

from .ports import ConfigStore, MemberDirectory

__all__ = ["ConfigRegisteredNumbers"]


class ConfigRegisteredNumbers:
    """A :class:`~snoozehire.notify.whatsapp_webhook.RegisteredNumbers` over the member
    directory and their configs (``notify.whatsapp_number``)."""

    def __init__(self, *, members: MemberDirectory, configs: ConfigStore) -> None:
        self._members = members
        self._configs = configs

    async def holders(self, number: str) -> list[MemberId]:
        """Every member (active or not) whose config registers ``number``."""
        wanted = normalize_number(number)
        if not wanted:
            return []
        found: list[MemberId] = []
        for member in await self._members.list_members():
            config = await self._configs.load(member.id)
            registered = config.notify.whatsapp_number if config is not None else None
            if registered and normalize_number(registered) == wanted:
                found.append(member.id)
        return found

    async def member_for(self, number: str) -> MemberId | None:
        """The single active member holding ``number``, else None."""
        holders = await self.holders(number)
        if len(holders) != 1:
            return None
        member = await self._members.get(holders[0])
        return member.id if member is not None and member.active else None
