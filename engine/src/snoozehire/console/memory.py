"""In-memory implementations of the console's own ports (laptop mode, demos, tests).

``InMemoryMemberDirectory`` seeded from :class:`ServerConfig` is enough for a laptop or
a small server; durable versions arrive with core at integration.
"""

from __future__ import annotations

from collections.abc import Iterable

from snoozehire.contracts._base import MemberId
from snoozehire.contracts.config import MemberInfo, ServerConfig, SnoozeHireConfig

from .reserved import is_reserved

__all__ = ["InMemoryConfigStore", "InMemoryMemberDirectory"]


class InMemoryMemberDirectory:
    """A :class:`~snoozehire.console.ports.MemberDirectory` held in a dict."""

    def __init__(self, members: Iterable[MemberInfo] = ()) -> None:
        self._members: dict[str, MemberInfo] = {m.id: m for m in members}
        reserved = [m for m in self._members if is_reserved(m)]
        if reserved:
            msg = f"reserved member IDs: {reserved}"
            raise ValueError(msg)

    @classmethod
    def from_server_config(cls, config: ServerConfig) -> InMemoryMemberDirectory:
        """Seed from the server config's member list."""
        return cls(config.members)

    async def list_members(self) -> list[MemberInfo]:
        """Every member sorted by ID."""
        return [self._members[k] for k in sorted(self._members)]

    async def get(self, member_id: MemberId) -> MemberInfo | None:
        """One member by ID."""
        return self._members.get(member_id)

    async def by_login(self, login: str) -> MemberInfo | None:
        """Match ``tailscale_login`` case-insensitively."""
        wanted = login.strip().lower()
        if not wanted:
            return None
        for member in self._members.values():
            if member.tailscale_login and member.tailscale_login.strip().lower() == wanted:
                return member
        return None

    async def save(self, member: MemberInfo) -> MemberInfo:
        """Add or replace ``member``; a Tailscale login may belong to one member only and
        engine-reserved IDs are refused."""
        if is_reserved(member.id):
            msg = f"the member ID {member.id!r} is reserved by SnoozeHire"
            raise ValueError(msg)
        if member.tailscale_login:
            owner = await self.by_login(member.tailscale_login)
            if owner is not None and owner.id != member.id:
                msg = "that Tailscale login already belongs to another member"
                raise ValueError(msg)
        self._members[member.id] = member
        return member


class InMemoryConfigStore:
    """A :class:`~snoozehire.console.ports.ConfigStore` held in a dict."""

    def __init__(self, configs: Iterable[SnoozeHireConfig] = ()) -> None:
        self._configs: dict[str, SnoozeHireConfig] = {c.member_id: c for c in configs}

    async def load(self, member_id: MemberId) -> SnoozeHireConfig | None:
        """The member's config, or None."""
        return self._configs.get(member_id)

    async def save(self, config: SnoozeHireConfig) -> None:
        """Store ``config``."""
        self._configs[config.member_id] = config
