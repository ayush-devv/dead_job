"""The durable :class:`~snoozehire.outreach.store.OutreachStore` on the core tables
(ADR-0009; O4-O7, R1, S6, TM2, PV3).

* ``contacts``: one row per member and address, keyed by the deterministic contact ID,
  with the verification status and the ``allowlisted`` flag the policy layer reads,
  and the whole :class:`Contact` in ``data``.
* ``outreach_messages``: the sent log. The idempotency key and the Message-ID are
  unique in the database, so a second row for the same email cannot exist (R1); the
  whole :class:`OutreachMessage` is in ``data``.
* ``suppressions``: permanent opt-outs and bounces (O6). The policy layer checks the
  same rows on every ``send_email`` authorisation (S6), so a suppression written by
  one engine process refuses a send from any other.
* ``outreach_replies_seen``: replies already processed (dedup by Message-ID).

Every query filters on the calling member (TM2). Rows written by other code without
the outreach ``data`` are ignored. Retention (PV3) deletes old contacts and messages
with the other third-party data (:mod:`snoozehire.store.retention`); :meth:`prune`
only drops old seen-reply markers.
"""

from __future__ import annotations

from collections.abc import Collection
from datetime import datetime
from typing import Any, cast

from pydantic import ValidationError
from sqlalchemy import Table, delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from snoozehire.store.db import Database, insert_ignore, lock_member, rowcount
from snoozehire.store.models import (
    ContactRow,
    OutreachMessageRow,
    OutreachReplySeenRow,
    SuppressionRow,
)

from .models import (
    Contact,
    MessageStatus,
    OutreachMessage,
    Suppression,
    SuppressionReason,
    email_domain,
)
from .store import merge_contact

__all__ = ["SqlOutreachStore"]

_NAME_MAX = 256
_COMPANY_MAX = 512
_SUBJECT_MAX = 256


def _contact(row: ContactRow | None) -> Contact | None:
    if row is None or not row.data:
        return None
    try:
        return Contact.model_validate(row.data)
    except ValidationError:
        return None


def _message(row: OutreachMessageRow | None) -> OutreachMessage | None:
    if row is None or not row.data:
        return None
    try:
        return OutreachMessage.model_validate(row.data)
    except ValidationError:
        return None


def _write_contact(row: ContactRow, contact: Contact) -> None:
    row.email = contact.email
    row.name = contact.name[:_NAME_MAX]
    row.company = contact.company[:_COMPANY_MAX]
    row.verification = (
        contact.verification.status.value if contact.verification is not None else "unchecked"
    )
    # The policy layer's allowlist flag (S3): attached to an opportunity and either
    # verified or approved by the member. The sender still checks the opportunity.
    row.allowlisted = bool(contact.opportunity_ids) and (
        contact.verified or contact.member_approved
    )
    row.source = contact.source.value
    row.data = contact.model_dump(mode="json")
    row.created_at = contact.created_at
    row.updated_at = contact.updated_at


def _write_message(row: OutreachMessageRow, message: OutreachMessage) -> None:
    row.contact_id = message.contact_id
    row.opportunity_id = message.opportunity_id
    row.campaign = message.campaign
    row.sequence = message.sequence
    row.message_id = message.message_id
    row.idempotency_key = message.idempotency_key
    row.status = message.status.value
    row.subject = message.subject[:_SUBJECT_MAX]
    row.sent_at = message.sent_at
    row.replied_at = message.replied_at
    row.bounced_at = message.replied_at if message.status is MessageStatus.BOUNCED else None
    row.created_at = message.created_at
    row.data = message.model_dump(mode="json")


def _reason(value: str) -> SuppressionReason:
    try:
        return SuppressionReason(value)
    except ValueError:
        return SuppressionReason.MANUAL


class SqlOutreachStore:
    """An :class:`~snoozehire.outreach.store.OutreachStore` on the engine database."""

    def __init__(self, db: Database) -> None:
        self._db = db

    # ------------------------------------------------------------------ contacts

    @staticmethod
    async def _contact_row(
        session: AsyncSession, member_id: str, contact_id: str
    ) -> ContactRow | None:
        stmt = select(ContactRow).where(
            ContactRow.member_id == member_id, ContactRow.id == contact_id
        )
        return (await session.execute(stmt)).scalar_one_or_none()

    async def _put_contact(self, contact: Contact, *, merge: bool) -> Contact:
        async with self._db.transaction() as session:
            await lock_member(session, contact.member_id)
            row = await self._contact_row(session, contact.member_id, contact.id)
            if row is None:
                clash = select(ContactRow.id).where(
                    ContactRow.member_id == contact.member_id, ContactRow.email == contact.email
                )
                if (await session.execute(clash)).first() is not None:
                    msg = "another contact record already holds this address"
                    raise ValueError(msg)
                row = ContactRow(id=contact.id, member_id=contact.member_id)
                session.add(row)
                stored = contact
            else:
                existing = _contact(row)
                stored = merge_contact(existing, contact) if merge and existing else contact
            _write_contact(row, stored)
        return stored

    async def upsert_contact(self, contact: Contact) -> Contact:
        """Insert ``contact`` or merge it into the stored one (allowlists unioned)."""
        return await self._put_contact(contact, merge=True)

    async def save_contact(self, contact: Contact) -> Contact:
        """Replace the stored contact with ``contact`` exactly."""
        return await self._put_contact(contact, merge=False)

    async def get_contact(self, member_id: str, contact_id: str) -> Contact | None:
        """One contact of ``member_id``, or None."""
        async with self._db.session() as session:
            return _contact(await self._contact_row(session, member_id, contact_id))

    async def find_contact_by_email(self, member_id: str, email: str) -> Contact | None:
        """The member's contact with this address, or None."""
        stmt = select(ContactRow).where(
            ContactRow.member_id == member_id,
            func.lower(ContactRow.email) == email.strip().lower(),
        )
        async with self._db.session() as session:
            return _contact((await session.execute(stmt)).scalars().first())

    async def contacts_for_company(self, member_id: str, company_key: str) -> list[Contact]:
        """The member's contacts at one normalised company (O7)."""
        stmt = select(ContactRow).where(ContactRow.member_id == member_id)
        async with self._db.session() as session:
            rows = (await session.execute(stmt)).scalars().all()
        contacts = (_contact(row) for row in rows)
        return [c for c in contacts if c is not None and c.company_key == company_key]

    # ------------------------------------------------------------------ messages

    async def save_message(self, message: OutreachMessage) -> OutreachMessage:
        """Insert or replace the message with the same idempotency key. A Message-ID
        that belongs to another message raises :class:`ValueError` (R1)."""
        async with self._db.transaction() as session:
            await lock_member(session, message.member_id)
            if await self._contact_row(session, message.member_id, message.contact_id) is None:
                msg = "the message's contact is not in the store"
                raise ValueError(msg)
            stmt = select(OutreachMessageRow).where(
                OutreachMessageRow.idempotency_key == message.idempotency_key
            )
            row = (await session.execute(stmt)).scalar_one_or_none()
            if row is not None and row.member_id != message.member_id:
                msg = "the idempotency key belongs to another member"
                raise ValueError(msg)
            other = select(OutreachMessageRow.id).where(
                OutreachMessageRow.message_id == message.message_id,
                OutreachMessageRow.idempotency_key != message.idempotency_key,
            )
            if (await session.execute(other)).first() is not None:
                msg = f"message_id {message.message_id!r} already belongs to another message"
                raise ValueError(msg)
            if row is None:
                row = OutreachMessageRow(member_id=message.member_id)
                session.add(row)
            _write_message(row, message)
        return message

    async def get_message(self, member_id: str, idempotency_key: str) -> OutreachMessage | None:
        """The message stored under ``idempotency_key``, or None."""
        stmt = select(OutreachMessageRow).where(
            OutreachMessageRow.member_id == member_id,
            OutreachMessageRow.idempotency_key == idempotency_key,
        )
        async with self._db.session() as session:
            return _message((await session.execute(stmt)).scalar_one_or_none())

    async def find_message_by_message_id(
        self, member_id: str, message_id: str
    ) -> OutreachMessage | None:
        """The message with this RFC 5322 Message-ID, or None."""
        stmt = select(OutreachMessageRow).where(
            OutreachMessageRow.member_id == member_id,
            OutreachMessageRow.message_id == message_id.strip(),
        )
        async with self._db.session() as session:
            return _message((await session.execute(stmt)).scalar_one_or_none())

    async def _messages(self, stmt: Any) -> list[OutreachMessage]:
        async with self._db.session() as session:
            rows = (await session.execute(stmt)).scalars().all()
        found = (_message(cast("OutreachMessageRow", row)) for row in rows)
        return [m for m in found if m is not None]

    async def messages_for_contact(self, member_id: str, contact_id: str) -> list[OutreachMessage]:
        """Every message to one contact, oldest first."""
        stmt = select(OutreachMessageRow).where(
            OutreachMessageRow.member_id == member_id, OutreachMessageRow.contact_id == contact_id
        )
        rows = await self._messages(stmt)
        return sorted(rows, key=lambda m: (m.sequence, m.created_at))

    async def list_messages(
        self,
        member_id: str,
        *,
        statuses: Collection[MessageStatus] | None = None,
        campaign: str | None = None,
    ) -> list[OutreachMessage]:
        """The member's messages, oldest first, optionally filtered."""
        stmt = select(OutreachMessageRow).where(OutreachMessageRow.member_id == member_id)
        if statuses is not None:
            stmt = stmt.where(OutreachMessageRow.status.in_([s.value for s in statuses]))
        if campaign is not None:
            stmt = stmt.where(OutreachMessageRow.campaign == campaign)
        stmt = stmt.order_by(OutreachMessageRow.created_at, OutreachMessageRow.id)
        return await self._messages(stmt)

    async def last_sent_at(self, member_id: str) -> datetime | None:
        """When the member's most recent email went out (spacing, O4)."""
        stmt = select(func.max(OutreachMessageRow.sent_at)).where(
            OutreachMessageRow.member_id == member_id
        )
        async with self._db.session() as session:
            return (await session.execute(stmt)).scalar_one_or_none()

    # ------------------------------------------------------------------ suppression

    async def suppress(self, entry: Suppression) -> None:
        """Add a permanent suppression (O6); adding it twice is a no-op."""
        values = {
            "member_id": entry.member_id,
            "address": entry.address,
            "reason": entry.reason.value,
            "created_at": entry.created_at,
        }
        table = cast("Table", SuppressionRow.__table__)
        async with self._db.transaction() as session:
            await session.execute(
                insert_ignore(self._db.dialect, table, values, ["member_id", "address"])
            )

    async def suppression_for(self, member_id: str, email: str) -> Suppression | None:
        """The entry suppressing ``email`` (address, ``@domain`` or bare domain)."""
        address = email.strip().lower()
        domain = email_domain(address)
        candidates = [address, f"@{domain}", domain] if domain else [address]
        stmt = (
            select(SuppressionRow)
            .where(SuppressionRow.member_id == member_id, SuppressionRow.address.in_(candidates))
            .order_by(SuppressionRow.id)
        )
        async with self._db.session() as session:
            row = (await session.execute(stmt)).scalars().first()
        if row is None:
            return None
        return Suppression(
            member_id=member_id,
            address=row.address,
            reason=_reason(row.reason),
            created_at=row.created_at,
        )

    async def mark_reply_seen(self, member_id: str, message_id: str) -> bool:
        """Record that an incoming message was processed; False if it already was."""
        values = {"member_id": member_id, "message_id": message_id.strip()[:256]}
        table = cast("Table", OutreachReplySeenRow.__table__)
        async with self._db.transaction() as session:
            result = await session.execute(
                insert_ignore(self._db.dialect, table, values, ["member_id", "message_id"])
            )
        return rowcount(result) == 1

    # ------------------------------------------------------------------ retention (PV3)

    async def prune(self, member_id: str, before: datetime) -> int:
        """Drop the member's seen-reply markers older than ``before`` (PV3). Contacts and
        messages are pruned with the other third-party rows; suppressions are kept for
        good (O6)."""
        async with self._db.transaction() as session:
            result = await session.execute(
                delete(OutreachReplySeenRow)
                .where(
                    OutreachReplySeenRow.member_id == member_id,
                    OutreachReplySeenRow.seen_at < before,
                )
                .execution_options(synchronize_session=False)
            )
        return rowcount(result)
