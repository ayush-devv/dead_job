"""Persistence protocol for outreach records, plus an in-memory implementation
(ADR-0009: Contact, OutreachMessage, Suppression; O4, O6, O7, R1, TM2).

:class:`OutreachStore` is what this module codes against. The durable version is
:class:`~snoozehire.outreach.sql_store.SqlOutreachStore` on the core tables, whose
unique constraints on the idempotency key and the Message-ID make the sent log
exactly-once in the database itself; the engine uses it, so opt-outs, bounces and the
sent log survive a restart (O6, R1). Every method takes the calling member's ID and
never returns another member's rows (TM2).

:class:`InMemoryOutreachStore` is a faithful single-process implementation for tests
and dry runs. It is not durable.
"""

from __future__ import annotations

from collections.abc import Collection
from datetime import datetime
from typing import Protocol, runtime_checkable

from .models import Contact, MessageStatus, OutreachMessage, Suppression

__all__ = ["InMemoryOutreachStore", "OutreachStore", "merge_contact"]


@runtime_checkable
class OutreachStore(Protocol):
    """Member-scoped storage of contacts, the sent log and the suppression list."""

    async def upsert_contact(self, contact: Contact) -> Contact:
        """Insert ``contact`` or merge it into the stored one with the same ID: the
        opportunity allowlists are unioned and newer verification/genuineness kept."""
        ...

    async def save_contact(self, contact: Contact) -> Contact:
        """Replace the stored contact with ``contact`` exactly."""
        ...

    async def get_contact(self, member_id: str, contact_id: str) -> Contact | None:
        """Return one contact of ``member_id``, or None."""
        ...

    async def find_contact_by_email(self, member_id: str, email: str) -> Contact | None:
        """Return the member's contact with this address, or None."""
        ...

    async def contacts_for_company(self, member_id: str, company_key: str) -> list[Contact]:
        """Return the member's contacts at one normalised company (O7)."""
        ...

    async def save_message(self, message: OutreachMessage) -> OutreachMessage:
        """Insert or replace the message with the same ``idempotency_key``."""
        ...

    async def get_message(self, member_id: str, idempotency_key: str) -> OutreachMessage | None:
        """Return the message stored under ``idempotency_key``, or None."""
        ...

    async def find_message_by_message_id(
        self, member_id: str, message_id: str
    ) -> OutreachMessage | None:
        """Return the message with this RFC 5322 Message-ID (sent-log check, reply match)."""
        ...

    async def messages_for_contact(self, member_id: str, contact_id: str) -> list[OutreachMessage]:
        """Return every message to one contact, oldest first."""
        ...

    async def list_messages(
        self,
        member_id: str,
        *,
        statuses: Collection[MessageStatus] | None = None,
        campaign: str | None = None,
    ) -> list[OutreachMessage]:
        """Return the member's messages, oldest first, optionally filtered."""
        ...

    async def last_sent_at(self, member_id: str) -> datetime | None:
        """When the member's most recent email went out (spacing, O4)."""
        ...

    async def suppress(self, entry: Suppression) -> None:
        """Add a permanent suppression entry (O6). Adding it twice is a no-op."""
        ...

    async def suppression_for(self, member_id: str, email: str) -> Suppression | None:
        """Return the entry that suppresses ``email`` (address or domain), or None."""
        ...

    async def mark_reply_seen(self, member_id: str, message_id: str) -> bool:
        """Record that an incoming message was processed; False if it already was."""
        ...


class InMemoryOutreachStore:
    """An :class:`OutreachStore` held in dicts (single process, not durable)."""

    def __init__(self) -> None:
        self._contacts: dict[tuple[str, str], Contact] = {}
        self._messages: dict[tuple[str, str], OutreachMessage] = {}
        self._suppressions: dict[tuple[str, str], Suppression] = {}
        self._seen_replies: set[tuple[str, str]] = set()

    # ------------------------------------------------------------------ contacts

    async def upsert_contact(self, contact: Contact) -> Contact:
        existing = self._contacts.get((contact.member_id, contact.id))
        merged = contact if existing is None else merge_contact(existing, contact)
        self._contacts[(contact.member_id, contact.id)] = merged
        return merged

    async def save_contact(self, contact: Contact) -> Contact:
        self._contacts[(contact.member_id, contact.id)] = contact
        return contact

    async def get_contact(self, member_id: str, contact_id: str) -> Contact | None:
        return self._contacts.get((member_id, contact_id))

    async def find_contact_by_email(self, member_id: str, email: str) -> Contact | None:
        address = email.strip().lower()
        return next(
            (
                c
                for (owner, _), c in self._contacts.items()
                if owner == member_id and c.email == address
            ),
            None,
        )

    async def contacts_for_company(self, member_id: str, company_key: str) -> list[Contact]:
        return [
            c
            for (owner, _), c in self._contacts.items()
            if owner == member_id and c.company_key == company_key
        ]

    # ------------------------------------------------------------------ messages

    async def save_message(self, message: OutreachMessage) -> OutreachMessage:
        for (owner, key), other in self._messages.items():
            if (
                owner == message.member_id
                and key != message.idempotency_key
                and other.message_id == message.message_id
            ):
                msg = f"message_id {message.message_id!r} already belongs to another message"
                raise ValueError(msg)
        self._messages[(message.member_id, message.idempotency_key)] = message
        return message

    async def get_message(self, member_id: str, idempotency_key: str) -> OutreachMessage | None:
        return self._messages.get((member_id, idempotency_key))

    async def find_message_by_message_id(
        self, member_id: str, message_id: str
    ) -> OutreachMessage | None:
        wanted = message_id.strip()
        return next(
            (
                m
                for (owner, _), m in self._messages.items()
                if owner == member_id and m.message_id == wanted
            ),
            None,
        )

    async def messages_for_contact(self, member_id: str, contact_id: str) -> list[OutreachMessage]:
        rows = [
            m
            for (owner, _), m in self._messages.items()
            if owner == member_id and m.contact_id == contact_id
        ]
        return sorted(rows, key=lambda m: (m.sequence, m.created_at))

    async def list_messages(
        self,
        member_id: str,
        *,
        statuses: Collection[MessageStatus] | None = None,
        campaign: str | None = None,
    ) -> list[OutreachMessage]:
        rows = [
            m
            for (owner, _), m in self._messages.items()
            if owner == member_id
            and (statuses is None or m.status in statuses)
            and (campaign is None or m.campaign == campaign)
        ]
        return sorted(rows, key=lambda m: m.created_at)

    async def last_sent_at(self, member_id: str) -> datetime | None:
        times = [
            m.sent_at
            for (owner, _), m in self._messages.items()
            if owner == member_id and m.sent_at is not None
        ]
        return max(times) if times else None

    # ------------------------------------------------------------------ suppression

    async def suppress(self, entry: Suppression) -> None:
        self._suppressions.setdefault((entry.member_id, entry.address), entry)

    async def suppression_for(self, member_id: str, email: str) -> Suppression | None:
        return next(
            (
                s
                for (owner, _), s in self._suppressions.items()
                if owner == member_id and s.matches(email)
            ),
            None,
        )

    async def mark_reply_seen(self, member_id: str, message_id: str) -> bool:
        key = (member_id, message_id.strip())
        if key in self._seen_replies:
            return False
        self._seen_replies.add(key)
        return True

    # ------------------------------------------------------------------ retention (PV3)

    async def prune(self, member_id: str, before: datetime) -> int:
        """Forget the member's messages whose last activity is older than ``before``,
        then contacts last updated before it that no remaining message refers to (PV3).
        Suppressions are kept for good (O6); the policy layer's idempotency key, not
        this store, refuses a second send (R1). Returns how many records went."""
        old_messages = [
            key
            for key, m in self._messages.items()
            if key[0] == member_id and _last_activity(m) < before
        ]
        for key in old_messages:
            del self._messages[key]
        mailed = {m.contact_id for (owner, _), m in self._messages.items() if owner == member_id}
        old_contacts = [
            key
            for key, c in self._contacts.items()
            if key[0] == member_id and c.updated_at < before and c.id not in mailed
        ]
        for key in old_contacts:
            del self._contacts[key]
        return len(old_messages) + len(old_contacts)


def _last_activity(message: OutreachMessage) -> datetime:
    """When a message last changed: created, sent or replied to."""
    times = (message.created_at, message.sent_at, message.replied_at)
    return max(t for t in times if t is not None)


def merge_contact(existing: Contact, incoming: Contact) -> Contact:
    """The :meth:`OutreachStore.upsert_contact` merge: the opportunity allowlists are
    unioned, newer verification and genuineness win, and a member approval sticks."""
    merged_ids = list(dict.fromkeys([*existing.opportunity_ids, *incoming.opportunity_ids]))
    return existing.model_copy(
        update={
            "opportunity_ids": merged_ids,
            "name": existing.name or incoming.name,
            "pattern": existing.pattern or incoming.pattern,
            "verification": incoming.verification or existing.verification,
            "genuineness": incoming.genuineness or existing.genuineness,
            "member_approved": existing.member_approved or incoming.member_approved,
            "updated_at": incoming.updated_at,
        }
    )
