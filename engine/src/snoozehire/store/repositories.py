"""Member-scoped repositories for the ADR-0009 entities (TM2, E1, C10, ON11, BF4, BF10,
E3-E5, O4-O7, PV6, H5).

A repository is bound to one member when it is created (:class:`MemberScope`), and every
query it runs filters on that member, so code holding Asha's scope cannot read or
change Bob's rows (TM2). Writing a contract object that names another member raises
:class:`~snoozehire.contracts.errors.MemberScopeViolation`.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Iterable, Mapping
from datetime import datetime
from typing import Any, cast

from pydantic import JsonValue, TypeAdapter
from sqlalchemy import Table, delete, func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from snoozehire.contracts._base import Identifier, utc_now
from snoozehire.contracts.config import MemberInfo, MemberRole, SnoozeHireConfig
from snoozehire.contracts.connectors import (
    ActionItem,
    InboxEvent,
    PortalAccount,
    SecretRef,
)
from snoozehire.contracts.errors import IdempotencyConflict, MemberScopeViolation, NotFound
from snoozehire.contracts.resume import FactBank, IterationRecord, Profile, Provenance, QaEntry
from snoozehire.contracts.tools import EvidenceRef

from .db import Database, insert_ignore, lock_member
from .models import (
    NONE,
    ActionItemRow,
    ApplicationRow,
    ContactRow,
    EvidenceRow,
    FactBankItemRow,
    FactBankVersionRow,
    InboxEventRow,
    MemberRow,
    MemberSettingsRow,
    OutreachMessageRow,
    PortalAccountRow,
    ProfileRow,
    RunLogRow,
    ScoreIterationRow,
    StandingAnswerRow,
    SuppressionRow,
)
from .opportunities import new_id

__all__ = [
    "ApplicationRepository",
    "ContactRepository",
    "EvidenceRepository",
    "FactBankRepository",
    "InboxRepository",
    "MemberRepository",
    "MemberScope",
    "OutreachRepository",
    "PortalAccountRepository",
    "ProfileRepository",
    "QaRepository",
    "RunLogRepository",
    "SettingsRepository",
    "SuppressionRepository",
]

_MEMBER_ID: TypeAdapter[str] = TypeAdapter(Identifier)
_EMAIL = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def _check_member(member_id: str) -> str:
    return _MEMBER_ID.validate_python(member_id)


class _Scoped:
    def __init__(self, db: Database, member_id: str) -> None:
        self._db = db
        self.member_id = _check_member(member_id)

    def _own(self, member_id: str, what: str) -> None:
        if member_id != self.member_id:
            msg = f"{what} belongs to member {member_id!r}, not {self.member_id!r}"
            raise MemberScopeViolation(msg)


# --------------------------------------------------------------------------- members (TM2, TM6)


def _to_member(row: MemberRow) -> MemberInfo:
    return MemberInfo(
        id=row.member_id,
        display_name=row.display_name,
        role=MemberRole(row.role),
        active=row.active,
        tailscale_login=row.tailscale_login,
    )


class MemberRepository:
    """Team members (TM2, TM6). Not member-scoped: used by admin and server code."""

    def __init__(self, db: Database) -> None:
        self._db = db

    async def save(self, member: MemberInfo) -> MemberInfo:
        """Create or update a member."""
        async with self._db.transaction() as session:
            await lock_member(session, member.id)
            row = await session.get(MemberRow, member.id)
            if row is None:
                row = MemberRow(member_id=member.id, created_at=utc_now())
                session.add(row)
            row.display_name, row.role, row.active = (
                member.display_name,
                member.role.value,
                member.active,
            )
            row.tailscale_login, row.updated_at = member.tailscale_login, utc_now()
        return member

    async def get(self, member_id: str) -> MemberInfo | None:
        """One member, or None."""
        async with self._db.session() as session:
            row = await session.get(MemberRow, member_id)
            return None if row is None else _to_member(row)

    async def by_login(self, tailscale_login: str) -> MemberInfo | None:
        """The member mapped to a Tailscale identity (TM5)."""
        stmt = select(MemberRow).where(MemberRow.tailscale_login == tailscale_login)
        async with self._db.session() as session:
            row = (await session.execute(stmt)).scalar_one_or_none()
            return None if row is None else _to_member(row)

    async def list(self, *, active_only: bool = False) -> list[MemberInfo]:
        """Every member, sorted by ID."""
        stmt = select(MemberRow).order_by(MemberRow.member_id)
        if active_only:
            stmt = stmt.where(MemberRow.active.is_(True))
        async with self._db.session() as session:
            return [_to_member(r) for r in (await session.execute(stmt)).scalars()]

    async def set_active(self, member_id: str, active: bool) -> None:
        """Activate or deactivate a member (``member remove`` keeps data until PV4 delete)."""
        async with self._db.transaction() as session:
            row = await session.get(MemberRow, member_id)
            if row is None:
                msg = f"no member {member_id!r}"
                raise NotFound(msg)
            row.active, row.updated_at = active, utc_now()


# --------------------------------------------------------------------------- settings (G1)


class SettingsRepository(_Scoped):
    """The member's last validated config snapshot (G1)."""

    async def save(self, config: SnoozeHireConfig) -> None:
        """Store ``config`` (it must be this member's)."""
        self._own(config.member_id, "config")
        async with self._db.transaction() as session:
            await lock_member(session, self.member_id)
            row = await session.get(MemberSettingsRow, self.member_id)
            if row is None:
                row = MemberSettingsRow(member_id=self.member_id)
                session.add(row)
            row.schema_version = config.schema_version
            row.config = config.model_dump(mode="json")
            row.updated_at = utc_now()

    async def load(self) -> SnoozeHireConfig | None:
        """The stored snapshot, or None."""
        async with self._db.session() as session:
            row = await session.get(MemberSettingsRow, self.member_id)
        return None if row is None else SnoozeHireConfig.model_validate(row.config)


# --------------------------------------------------------------------------- profile (ON11)


class FactBankRepository:
    """Versioned fact-bank storage; implements
    :class:`~snoozehire.contracts.resume.FactBankProvider` (ON2, ON11, C10)."""

    def __init__(self, db: Database) -> None:
        self._db = db

    async def latest(self, member_id: str) -> FactBank | None:
        """The newest fact bank of ``member_id``, or None before import."""
        stmt = (
            select(FactBankVersionRow)
            .where(FactBankVersionRow.member_id == member_id)
            .order_by(FactBankVersionRow.version.desc())
            .limit(1)
        )
        async with self._db.session() as session:
            row = (await session.execute(stmt)).scalar_one_or_none()
        return None if row is None else FactBank.model_validate(row.data)

    async def get(self, member_id: str, version: int) -> FactBank | None:
        """One specific version (C10 provenance)."""
        stmt = select(FactBankVersionRow).where(
            FactBankVersionRow.member_id == member_id, FactBankVersionRow.version == version
        )
        async with self._db.session() as session:
            row = (await session.execute(stmt)).scalar_one_or_none()
        return None if row is None else FactBank.model_validate(row.data)

    async def save(self, fact_bank: FactBank) -> FactBank:
        """Store a new immutable version; the version number is assigned here."""
        member_id = fact_bank.member_id
        async with self._db.transaction() as session:
            await lock_member(session, member_id)
            current = (
                await session.execute(
                    select(func.max(FactBankVersionRow.version)).where(
                        FactBankVersionRow.member_id == member_id
                    )
                )
            ).scalar_one()
            saved = fact_bank.model_copy(update={"version": int(current or 0) + 1})
            session.add(
                FactBankVersionRow(
                    member_id=member_id,
                    version=saved.version,
                    data=saved.model_dump(mode="json"),
                    created_at=saved.created_at,
                )
            )
            for item in saved.items:
                session.add(
                    FactBankItemRow(
                        member_id=member_id,
                        version=saved.version,
                        item_id=item.id,
                        kind=item.kind.value,
                        text=item.text,
                        data=item.model_dump(mode="json"),
                    )
                )
        return saved


class ProfileRepository(_Scoped):
    """Versioned profiles (ON3, ON4, ON11)."""

    async def save(self, profile: Profile) -> Profile:
        """Store a new version (number assigned here)."""
        self._own(profile.member_id, "profile")
        async with self._db.transaction() as session:
            await lock_member(session, self.member_id)
            current = (
                await session.execute(
                    select(func.max(ProfileRow.version)).where(
                        ProfileRow.member_id == self.member_id
                    )
                )
            ).scalar_one()
            saved = profile.model_copy(update={"version": int(current or 0) + 1})
            session.add(
                ProfileRow(
                    member_id=self.member_id,
                    version=saved.version,
                    data=saved.model_dump(mode="json"),
                )
            )
        return saved

    async def latest(self) -> Profile | None:
        """The newest profile, or None."""
        stmt = (
            select(ProfileRow)
            .where(ProfileRow.member_id == self.member_id)
            .order_by(ProfileRow.version.desc())
            .limit(1)
        )
        async with self._db.session() as session:
            row = (await session.execute(stmt)).scalar_one_or_none()
        return None if row is None else Profile.model_validate(row.data)


class QaRepository(_Scoped):
    """The Q&A bank (BF10): list, use counts, export and import."""

    async def upsert(self, entry: QaEntry) -> QaEntry:
        """Create or replace the answer for ``(key, country)``."""
        country = entry.country or NONE
        async with self._db.transaction() as session:
            await lock_member(session, self.member_id)
            stmt = select(StandingAnswerRow).where(
                StandingAnswerRow.member_id == self.member_id,
                StandingAnswerRow.key == entry.key,
                StandingAnswerRow.country == country,
            )
            row = (await session.execute(stmt)).scalar_one_or_none()
            now = utc_now()
            if row is None:
                row = StandingAnswerRow(
                    member_id=self.member_id, key=entry.key, country=country, created_at=now
                )
                session.add(row)
            saved = entry.model_copy(update={"updated_at": now})
            row.data, row.times_used, row.updated_at = (
                saved.model_dump(mode="json"),
                saved.times_used,
                now,
            )
        return saved

    async def get(self, key: str, country: str | None = None) -> QaEntry | None:
        """The answer for ``country``, else the country-neutral one (ON12)."""
        countries = [country.upper(), NONE] if country else [NONE]
        stmt = select(StandingAnswerRow).where(
            StandingAnswerRow.member_id == self.member_id,
            StandingAnswerRow.key == key,
            StandingAnswerRow.country.in_(countries),
        )
        async with self._db.session() as session:
            rows = (await session.execute(stmt)).scalars().all()
        rows = sorted(rows, key=lambda r: r.country == NONE)
        return None if not rows else self._entry(rows[0])

    def _entry(self, row: StandingAnswerRow) -> QaEntry:
        return QaEntry.model_validate({**row.data, "times_used": row.times_used})

    async def mark_used(self, key: str, country: str | None = None) -> None:
        """Count one use of an answer (BF10 stats)."""
        async with self._db.transaction() as session:
            await session.execute(
                update(StandingAnswerRow)
                .where(
                    StandingAnswerRow.member_id == self.member_id,
                    StandingAnswerRow.key == key,
                    StandingAnswerRow.country == (country.upper() if country else NONE),
                )
                .values(times_used=StandingAnswerRow.times_used + 1, updated_at=utc_now())
                .execution_options(synchronize_session=False)
            )

    async def export(self) -> list[QaEntry]:
        """Every entry, sorted by key then country (BF10 export)."""
        stmt = (
            select(StandingAnswerRow)
            .where(StandingAnswerRow.member_id == self.member_id)
            .order_by(StandingAnswerRow.key, StandingAnswerRow.country)
        )
        async with self._db.session() as session:
            return [self._entry(r) for r in (await session.execute(stmt)).scalars()]

    async def import_entries(self, entries: Iterable[QaEntry]) -> int:
        """Upsert many entries (BF10 import); returns how many."""
        count = 0
        for entry in entries:
            await self.upsert(entry)
            count += 1
        return count


# --------------------------------------------------------------------------- outreach (O1-O7)


class ContactRepository(_Scoped):
    """People to contact, with verification and allowlist status (O1, O2, ADR-0006)."""

    async def upsert(
        self,
        email: str,
        *,
        name: str = "",
        company: str = "",
        verification: str = "unknown",
        allowlisted: bool = False,
        source: str = "",
    ) -> str:
        """Create or update the contact with ``email``; returns its ID."""
        address = email.strip().lower()
        if not _EMAIL.fullmatch(address):
            msg = f"not an email address: {email!r}"
            raise ValueError(msg)
        async with self._db.transaction() as session:
            await lock_member(session, self.member_id)
            stmt = select(ContactRow).where(
                ContactRow.member_id == self.member_id, ContactRow.email == address
            )
            row = (await session.execute(stmt)).scalar_one_or_none()
            if row is None:
                row = ContactRow(id=new_id("contact"), member_id=self.member_id, email=address)
                session.add(row)
            row.name, row.company, row.verification = (
                name or row.name,
                company or row.company,
                verification,
            )
            row.allowlisted, row.source, row.updated_at = (
                allowlisted,
                source or row.source,
                utc_now(),
            )
            return row.id

    async def get(self, contact_id: str) -> dict[str, Any] | None:
        """The contact as a plain dict, or None."""
        stmt = select(ContactRow).where(
            ContactRow.member_id == self.member_id, ContactRow.id == contact_id
        )
        async with self._db.session() as session:
            row = (await session.execute(stmt)).scalar_one_or_none()
        if row is None:
            return None
        return {
            "id": row.id,
            "email": row.email,
            "name": row.name,
            "company": row.company,
            "verification": row.verification,
            "allowlisted": row.allowlisted,
            "source": row.source,
        }


class SuppressionRepository(_Scoped):
    """Permanent opt-outs (O6, S6): an address or a whole domain."""

    async def add(self, address: str, reason: str = "") -> None:
        """Suppress ``address`` (or a bare domain); adding twice is fine."""
        value = address.strip().lower()
        table = cast("Table", SuppressionRow.__table__)
        values = {
            "member_id": self.member_id,
            "address": value,
            "reason": reason,
            "created_at": utc_now(),
        }
        async with self._db.transaction() as session:
            await session.execute(
                insert_ignore(self._db.dialect, table, values, ["member_id", "address"])
            )

    async def is_suppressed(self, address: str) -> bool:
        """True when the address or its domain is suppressed."""
        value = address.strip().lower()
        stmt = select(SuppressionRow.id).where(
            SuppressionRow.member_id == self.member_id,
            SuppressionRow.address.in_([value, value.rsplit("@", 1)[-1]]),
        )
        async with self._db.session() as session:
            return (await session.execute(stmt)).first() is not None


class OutreachRepository(_Scoped):
    """Sent outreach with unique deterministic Message-IDs (O4, R1, ADR-0006)."""

    async def record(
        self,
        *,
        message_id: str,
        idempotency_key: str,
        campaign: str,
        status: str,
        sequence: int = 0,
        contact_id: str | None = None,
        opportunity_id: str | None = None,
        subject: str = "",
        sent_at: datetime | None = None,
    ) -> None:
        """Record one outgoing email; a repeated Message-ID or key raises
        :class:`IdempotencyConflict` (R1)."""
        try:
            async with self._db.transaction() as session:
                session.add(
                    OutreachMessageRow(
                        member_id=self.member_id,
                        contact_id=contact_id,
                        opportunity_id=opportunity_id,
                        campaign=campaign,
                        sequence=sequence,
                        message_id=message_id,
                        idempotency_key=idempotency_key,
                        status=status,
                        subject=subject,
                        sent_at=sent_at,
                    )
                )
        except IntegrityError:
            raise IdempotencyConflict(message_id) from None

    async def mark(self, message_id: str, *, status: str, at: datetime | None = None) -> None:
        """Update a message's status (``bounced``, ``replied``, ...)."""
        values: dict[str, Any] = {"status": status}
        if status == "bounced":
            values["bounced_at"] = at or utc_now()
        elif status == "replied":
            values["replied_at"] = at or utc_now()
        async with self._db.transaction() as session:
            await session.execute(
                update(OutreachMessageRow)
                .where(
                    OutreachMessageRow.member_id == self.member_id,
                    OutreachMessageRow.message_id == message_id,
                )
                .values(**values)
                .execution_options(synchronize_session=False)
            )

    async def status(self, message_id: str) -> str | None:
        """The status of one message, or None."""
        stmt = select(OutreachMessageRow.status).where(
            OutreachMessageRow.member_id == self.member_id,
            OutreachMessageRow.message_id == message_id,
        )
        async with self._db.session() as session:
            return (await session.execute(stmt)).scalar_one_or_none()


# --------------------------------------------------------------------------- vault pointers (BF4)


def _to_portal_account(row: PortalAccountRow) -> PortalAccount:
    return PortalAccount(
        member_id=row.member_id,
        host=row.host,
        username=row.username,
        email=row.email,
        password_ref=SecretRef(member_id=row.member_id, name=row.password_secret),
        created_by_engine=row.created_by_engine,
        confirmed=row.confirmed,
        created_at=row.created_at,
    )


class PortalAccountRepository(_Scoped):
    """host -> account; the password itself lives in the vault (BF4, B3, B5)."""

    async def save(self, account: PortalAccount) -> PortalAccount:
        """Create or replace the account for its host."""
        self._own(account.member_id, "portal account")
        self._own(account.password_ref.member_id, "password reference")
        host = account.host.strip().lower()
        async with self._db.transaction() as session:
            await lock_member(session, self.member_id)
            stmt = select(PortalAccountRow).where(
                PortalAccountRow.member_id == self.member_id, PortalAccountRow.host == host
            )
            row = (await session.execute(stmt)).scalar_one_or_none()
            if row is None:
                row = PortalAccountRow(member_id=self.member_id, host=host)
                session.add(row)
            row.username, row.email = account.username, account.email
            row.password_secret, row.created_by_engine = (
                account.password_ref.name,
                account.created_by_engine,
            )
            row.confirmed = account.confirmed
            row.created_at = account.created_at
        return account.model_copy(update={"host": host})

    async def get(self, host: str) -> PortalAccount | None:
        """The account on ``host``, or None."""
        stmt = select(PortalAccountRow).where(
            PortalAccountRow.member_id == self.member_id,
            PortalAccountRow.host == host.strip().lower(),
        )
        async with self._db.session() as session:
            row = (await session.execute(stmt)).scalar_one_or_none()
        return _to_portal_account(row) if row is not None else None

    async def list(self) -> list[PortalAccount]:
        """Every account of the member, by host."""
        stmt = (
            select(PortalAccountRow)
            .where(PortalAccountRow.member_id == self.member_id)
            .order_by(PortalAccountRow.host)
        )
        async with self._db.session() as session:
            rows = (await session.execute(stmt)).scalars().all()
        return [_to_portal_account(row) for row in rows]

    async def delete(self, host: str) -> None:
        """Forget the account on ``host`` (delete the vault secret separately)."""
        async with self._db.transaction() as session:
            await session.execute(
                delete(PortalAccountRow).where(
                    PortalAccountRow.member_id == self.member_id,
                    PortalAccountRow.host == host.strip().lower(),
                )
            )


# --------------------------------------------------------------------------- inbox (E3-E5)


class InboxRepository(_Scoped):
    """Classified mail and LinkedIn messages, deduplicated by external ID (E3, E4, E5)."""

    async def add(self, event: InboxEvent) -> tuple[InboxEvent, bool]:
        """Store ``event`` once; returns ``(stored event, created)``."""
        self._own(event.member_id, "inbox event")
        async with self._db.transaction() as session:
            await lock_member(session, self.member_id)
            stmt = select(InboxEventRow).where(
                InboxEventRow.member_id == self.member_id,
                InboxEventRow.channel == event.channel.value,
                InboxEventRow.external_id == event.external_id,
            )
            existing = (await session.execute(stmt)).scalar_one_or_none()
            if existing is not None:
                return InboxEvent.model_validate(existing.data), False
            stored = event.model_copy(update={"id": event.id or new_id("inbox")})
            row = InboxEventRow(
                id=stored.id,
                member_id=self.member_id,
                channel=stored.channel.value,
                external_id=stored.external_id,
                thread_id=stored.thread_id,
                classification=stored.classification.value if stored.classification else None,
                opportunity_id=stored.opportunity_id,
                received_at=stored.received_at,
                data=stored.model_dump(mode="json"),
            )
            session.add(row)
            await session.flush()
            for item in stored.action_items:
                session.add(self._action_row(item, row.id))
        return stored, True

    def _action_row(self, item: ActionItem, event_id: str | None) -> ActionItemRow:
        return ActionItemRow(
            member_id=self.member_id,
            inbox_event_id=event_id,
            opportunity_id=item.opportunity_id,
            kind=item.kind.value,
            title=item.title,
            deadline=item.deadline,
            done=item.done,
            data=item.model_dump(mode="json"),
        )

    async def list(self, *, limit: int = 100) -> list[InboxEvent]:
        """Newest events first."""
        stmt = (
            select(InboxEventRow)
            .where(InboxEventRow.member_id == self.member_id)
            .order_by(InboxEventRow.received_at.desc())
            .limit(max(1, min(limit, 1000)))
        )
        async with self._db.session() as session:
            return [
                InboxEvent.model_validate(r.data) for r in (await session.execute(stmt)).scalars()
            ]

    async def counts_since(self, since: datetime) -> dict[str, int]:
        """``{category: count}`` of events received at or after ``since`` (no category:
        ``other``). Counts only: the live view's mailbox shows no subject or sender."""
        stmt = (
            select(InboxEventRow.classification, func.count())
            .where(InboxEventRow.member_id == self.member_id, InboxEventRow.received_at >= since)
            .group_by(InboxEventRow.classification)
        )
        async with self._db.session() as session:
            rows = (await session.execute(stmt)).all()
        counts: dict[str, int] = {}
        for category, count in rows:
            key = str(category) if category else "other"
            counts[key] = counts.get(key, 0) + int(count)
        return counts

    async def has(self, external_id: str) -> bool:
        """True when an event with ``external_id`` is stored, on any channel (E3 dedup)."""
        stmt = (
            select(InboxEventRow.id)
            .where(
                InboxEventRow.member_id == self.member_id,
                InboxEventRow.external_id == external_id,
            )
            .limit(1)
        )
        async with self._db.session() as session:
            return (await session.execute(stmt)).first() is not None

    async def open_action_items(self) -> list[tuple[int, ActionItem]]:
        """Open action items with their IDs, earliest deadline first (E5)."""
        stmt = (
            select(ActionItemRow)
            .where(ActionItemRow.member_id == self.member_id, ActionItemRow.done.is_(False))
            .order_by(ActionItemRow.deadline.is_(None), ActionItemRow.deadline, ActionItemRow.id)
        )
        async with self._db.session() as session:
            rows = (await session.execute(stmt)).scalars().all()
        return [(r.id, ActionItem.model_validate(r.data)) for r in rows]

    async def mark_done(self, item_id: int) -> None:
        """Close one action item."""
        async with self._db.transaction() as session:
            stmt = select(ActionItemRow).where(
                ActionItemRow.member_id == self.member_id, ActionItemRow.id == item_id
            )
            row = (await session.execute(stmt)).scalar_one_or_none()
            if row is None:
                msg = f"no action item {item_id}"
                raise NotFound(msg)
            row.done = True
            row.data = {**row.data, "done": True}


# --------------------------------------------------------------------------- applications (C10)


class ApplicationRepository(_Scoped):
    """One application per opportunity, with loop rounds and provenance (C5-C7, C10, E1)."""

    async def ensure(self, opportunity_id: str, *, idempotency_key: str | None = None) -> str:
        """The application ID of ``opportunity_id``, created on first use."""
        async with self._db.transaction() as session:
            await lock_member(session, self.member_id)
            stmt = select(ApplicationRow).where(
                ApplicationRow.member_id == self.member_id,
                ApplicationRow.opportunity_id == opportunity_id,
            )
            row = (await session.execute(stmt)).scalar_one_or_none()
            if row is None:
                row = ApplicationRow(
                    id=new_id("app"),
                    member_id=self.member_id,
                    opportunity_id=opportunity_id,
                    idempotency_key=idempotency_key,
                )
                session.add(row)
            elif idempotency_key and row.idempotency_key is None:
                row.idempotency_key = idempotency_key
            return row.id

    async def _row(self, application_id: str) -> ApplicationRow:
        async with self._db.session() as session:
            stmt = select(ApplicationRow).where(
                ApplicationRow.member_id == self.member_id, ApplicationRow.id == application_id
            )
            row = (await session.execute(stmt)).scalar_one_or_none()
        if row is None:
            msg = f"no application {application_id!r}"
            raise NotFound(msg)
        return row

    async def record_iteration(self, application_id: str, record: IterationRecord) -> None:
        """Store one ATS-loop round (C5, C10); a round number is stored once."""
        await self._row(application_id)
        async with self._db.transaction() as session:
            session.add(
                ScoreIterationRow(
                    member_id=self.member_id,
                    application_id=application_id,
                    iteration=record.iteration,
                    ats_score=record.ats.total,
                    combined_score=record.combined_score,
                    data=record.model_dump(mode="json"),
                )
            )

    async def iterations(self, application_id: str) -> list[IterationRecord]:
        """Every stored round, in order."""
        stmt = (
            select(ScoreIterationRow)
            .where(
                ScoreIterationRow.member_id == self.member_id,
                ScoreIterationRow.application_id == application_id,
            )
            .order_by(ScoreIterationRow.iteration)
        )
        async with self._db.session() as session:
            rows = (await session.execute(stmt)).scalars().all()
        return [IterationRecord.model_validate(r.data) for r in rows]

    async def set_provenance(self, application_id: str, provenance: Provenance) -> None:
        """Record which resume went out and why (C10)."""
        self._own(provenance.member_id, "provenance")
        async with self._db.transaction() as session:
            stmt = select(ApplicationRow).where(
                ApplicationRow.member_id == self.member_id, ApplicationRow.id == application_id
            )
            row = (await session.execute(stmt)).scalar_one_or_none()
            if row is None:
                msg = f"no application {application_id!r}"
                raise NotFound(msg)
            row.provenance = provenance.model_dump(mode="json")
            row.fact_bank_version = provenance.fact_bank_version
            row.resume_sha256 = provenance.artifact.sha256
            row.resume_path = provenance.artifact.path

    async def mark_submitted(
        self, application_id: str, *, answers: dict[str, JsonValue], at: datetime | None = None
    ) -> None:
        """Record the answers that went out with the submit (E1)."""
        async with self._db.transaction() as session:
            stmt = select(ApplicationRow).where(
                ApplicationRow.member_id == self.member_id, ApplicationRow.id == application_id
            )
            row = (await session.execute(stmt)).scalar_one_or_none()
            if row is None:
                msg = f"no application {application_id!r}"
                raise NotFound(msg)
            row.status, row.answers, row.submitted_at = "submitted", dict(answers), at or utc_now()

    async def provenance(self, application_id: str) -> Provenance | None:
        """The stored provenance, or None."""
        row = await self._row(application_id)
        return None if row.provenance is None else Provenance.model_validate(row.provenance)


# --------------------------------------------------------------------------- evidence (BF3, PV6)


class EvidenceRepository(_Scoped):
    """References to evidence files in the member's directory (BF3, PV6)."""

    async def add(
        self,
        ref: EvidenceRef,
        *,
        opportunity_id: str | None = None,
        expires_at: datetime | None = None,
    ) -> int:
        """Store a reference; returns its ID."""
        async with self._db.transaction() as session:
            row = EvidenceRow(
                member_id=self.member_id,
                opportunity_id=opportunity_id,
                kind=ref.kind.value,
                path=ref.path,
                sha256=ref.sha256,
                label=ref.label,
                masked=ref.masked,
                captured_at=ref.captured_at,
                expires_at=expires_at,
            )
            session.add(row)
            await session.flush()
            return row.id

    async def list(self, opportunity_id: str) -> list[EvidenceRef]:
        """Evidence of one opportunity, oldest first."""
        stmt = (
            select(EvidenceRow)
            .where(
                EvidenceRow.member_id == self.member_id,
                EvidenceRow.opportunity_id == opportunity_id,
            )
            .order_by(EvidenceRow.id)
        )
        async with self._db.session() as session:
            rows = (await session.execute(stmt)).scalars().all()
        return [
            EvidenceRef.model_validate(
                {
                    "kind": r.kind,
                    "path": r.path,
                    "sha256": r.sha256,
                    "label": r.label,
                    "masked": r.masked,
                    "captured_at": r.captured_at,
                }
            )
            for r in rows
        ]

    async def expired(self, now: datetime | None = None) -> list[tuple[int, str]]:
        """``(id, path)`` of evidence past its retention date (PV6)."""
        moment = now or utc_now()
        stmt = select(EvidenceRow.id, EvidenceRow.path).where(
            EvidenceRow.member_id == self.member_id,
            EvidenceRow.expires_at.is_not(None),
            EvidenceRow.expires_at <= moment,
        )
        async with self._db.session() as session:
            return [(int(i), str(p)) for i, p in (await session.execute(stmt)).all()]

    async def forget(self, evidence_ids: Iterable[int]) -> None:
        """Drop references (after the files were deleted)."""
        ids = list(evidence_ids)
        if not ids:
            return
        async with self._db.transaction() as session:
            await session.execute(
                delete(EvidenceRow).where(
                    EvidenceRow.member_id == self.member_id, EvidenceRow.id.in_(ids)
                )
            )


# --------------------------------------------------------------------------- runs (H5, T4)


RUN_RUNNING, RUN_FINISHED, RUN_FAILED = "running", "finished", "failed"
RUN_INTERRUPTED = "interrupted"
_APPLIED = frozenset({"submitted", "submitted_unplanned"})
_RUN_ID_LIMIT = 128
_ESTIMATE_BASIS = 20
"""How many recent apply runs the T4 estimate averages over."""


def run_row_id(run_id: str) -> str:
    """The ``run_logs`` primary key of ``run_id``: itself, or a stable hash when it is
    longer than the column (a long member ID makes a long scheduled-run ID)."""
    if len(run_id) <= _RUN_ID_LIMIT:
        return run_id
    return "run-" + hashlib.sha256(run_id.encode("utf-8")).hexdigest()[:60]


def _number(value: object) -> float:
    return float(value) if isinstance(value, int | float) and not isinstance(value, bool) else 0.0


def _sum_usage(usages: Iterable[object]) -> dict[str, JsonValue]:
    """The field-wise sum of usage dicts (tokens, turns, cost)."""
    total: dict[str, float] = {}
    for usage in usages:
        if not isinstance(usage, dict):
            continue
        for key, value in cast("dict[str, object]", usage).items():
            total[key] = total.get(key, 0.0) + _number(value)
    return {k: (round(v, 6) if k == "cost_usd" else int(v)) for k, v in total.items()}


def _job_totals(jobs: dict[str, Any]) -> dict[str, JsonValue]:
    """H5 counts of an apply run from its per-job entries: applied, unknown, parked by
    reason, skipped by reason (the job's end status), errors."""
    parked: dict[str, int] = {}
    skipped: dict[str, int] = {}
    applied = unknown = errors = 0
    for raw in jobs.values():
        entry = cast("dict[str, Any]", raw) if isinstance(raw, dict) else {}
        status = str(entry.get("status", ""))
        if status in _APPLIED:
            applied += 1
        elif status == "unknown":
            unknown += 1
        elif status == "failed":
            errors += 1
        elif status == "parked":
            reason = str(entry.get("park_reason") or "other")
            parked[reason] = parked.get(reason, 0) + 1
        else:
            skipped[status or "other"] = skipped.get(status or "other", 0) + 1
    return {
        "jobs_done": len(jobs),
        "applied": applied,
        "unknown": unknown,
        "errors": errors,
        "parked": dict(sorted(parked.items())),
        "skipped": dict(sorted(skipped.items())),
    }


class RunLogRepository(_Scoped):
    """Run reports per module (H5, T4).

    A scheduled run opens one row (:meth:`open`). A module run closes it with its
    report (:meth:`close`); an apply run's job workflows each add their outcome and
    model usage (:meth:`add_job`), and the row closes itself when every job it started
    has reported. Both writes are idempotent, so a replayed step never counts twice."""

    async def open(
        self, run_id: str, module: str, *, jobs: int | None = None
    ) -> dict[str, JsonValue]:
        """Open the run (a second call is a no-op); ``jobs`` is how many job workflows
        an apply run started. Returns the summary it starts with, including the T4
        estimate: the member's recent tokens per job times ``jobs``."""
        summary: dict[str, JsonValue] = {"run_id": run_id}
        status = RUN_RUNNING
        if jobs is not None:
            summary["jobs_expected"] = jobs
            estimate = await self.estimate(jobs)
            if estimate is not None:
                summary["estimate"] = estimate
            if jobs == 0:
                status = RUN_FINISHED
        async with self._db.transaction() as session:
            table = cast("Table", RunLogRow.__table__)
            values: dict[str, Any] = {
                "id": run_row_id(run_id),
                "member_id": self.member_id,
                "module": module[:32],
                "status": status,
                "summary": summary,
                "usage": {},
                "started_at": utc_now(),
                "ended_at": utc_now() if status == RUN_FINISHED else None,
            }
            dialect = session.get_bind().dialect.name
            await session.execute(insert_ignore(dialect, table, values, ["id"]))
        return summary

    async def close(
        self, run_id: str, *, status: str, summary: Mapping[str, JsonValue] | None = None
    ) -> None:
        """Close a module run with its report (merged into the opening summary)."""
        async with self._db.transaction() as session:
            row = await self._row(session, run_id)
            if row is None:
                msg = f"no run {run_id!r}"
                raise NotFound(msg)
            row.status, row.ended_at = status[:16], utc_now()
            row.summary = {**row.summary, **(summary or {})}

    async def interrupt_running(
        self, reason: str, *, module: str | None = None, started_before: datetime | None = None
    ) -> int:
        """Close the runs still ``running`` (of ``module``, started before
        ``started_before``) as ``interrupted`` with ``reason``: a run whose process
        stopped, or whose jobs were reported to another run, never closes itself. A job
        that reports later is still added (:meth:`add_job`). Returns how many."""
        stmt = select(RunLogRow).where(
            RunLogRow.member_id == self.member_id, RunLogRow.status == RUN_RUNNING
        )
        if module is not None:
            stmt = stmt.where(RunLogRow.module == module[:32])
        if started_before is not None:
            stmt = stmt.where(RunLogRow.started_at < started_before)
        async with self._db.transaction() as session:
            rows = (await session.execute(stmt)).scalars().all()
            for row in rows:
                row.status, row.ended_at = RUN_INTERRUPTED, utc_now()
                row.summary = {**row.summary, "error": reason[:300]}
        return len(rows)

    async def add_job(
        self,
        run_id: str,
        opportunity_id: str,
        entry: Mapping[str, JsonValue],
        usage: Mapping[str, JsonValue],
        *,
        module: str = "apply",
    ) -> None:
        """Record one job workflow's outcome and usage on its run (H5, T4); recording
        the same job again replaces its entry. The row is created when the run was
        started without one (a console "run now")."""
        async with self._db.transaction() as session:
            await lock_member(session, self.member_id)  # check-then-write, see lock_member
            row = await self._row(session, run_id)
            if row is None:
                row = RunLogRow(
                    id=run_row_id(run_id),
                    member_id=self.member_id,
                    module=module[:32],
                    status=RUN_RUNNING,
                    summary={"run_id": run_id},
                    usage={},
                )
                session.add(row)
            summary = dict(row.summary or {})
            jobs = dict(cast("dict[str, Any]", summary.get("jobs") or {}))
            jobs[opportunity_id] = {**entry, "usage": dict(usage)}
            summary["jobs"] = jobs
            summary.update(_job_totals(jobs))
            row.summary = summary
            row.usage = _sum_usage(
                cast("dict[str, Any]", job).get("usage") for job in jobs.values()
            )
            expected = summary.get("jobs_expected")
            if isinstance(expected, int) and len(jobs) >= expected:
                row.status, row.ended_at = RUN_FINISHED, utc_now()

    async def estimate(self, jobs: int) -> dict[str, JsonValue] | None:
        """T4: estimated tokens and cost for ``jobs`` applications, from the average
        per job of the member's recent apply runs; None without history."""
        stmt = (
            select(RunLogRow.summary, RunLogRow.usage)
            .where(RunLogRow.member_id == self.member_id, RunLogRow.module == "apply")
            .order_by(RunLogRow.started_at.desc())
            .limit(_ESTIMATE_BASIS)
        )
        async with self._db.session() as session:
            rows = (await session.execute(stmt)).all()
        done = sum(int(_number(summary.get("jobs_done"))) for summary, _ in rows)
        if done <= 0 or jobs <= 0:
            return None
        totals = _sum_usage(u for _, u in rows)
        per_job = {k: _number(v) / done for k, v in totals.items()}
        return {
            "input_tokens": int(
                jobs
                * (
                    per_job.get("input_tokens", 0.0)
                    + per_job.get("cache_read_input_tokens", 0.0)
                    + per_job.get("cache_creation_input_tokens", 0.0)
                )
            ),
            "output_tokens": int(jobs * per_job.get("output_tokens", 0.0)),
            "cost_usd": round(jobs * per_job.get("cost_usd", 0.0), 4),
            "basis_jobs": done,
        }

    async def _row(self, session: AsyncSession, run_id: str) -> RunLogRow | None:
        stmt = select(RunLogRow).where(
            RunLogRow.member_id == self.member_id, RunLogRow.id == run_row_id(run_id)
        )
        return (await session.execute(stmt)).scalar_one_or_none()

    async def start(self, module: str) -> str:
        """Open a run; returns its ID (usable as the T4 run-budget subject)."""
        run_id = new_id("run")
        async with self._db.transaction() as session:
            session.add(RunLogRow(id=run_id, member_id=self.member_id, module=module))
        return run_id

    async def finish(
        self,
        run_id: str,
        *,
        status: str,
        summary: dict[str, JsonValue] | None = None,
        usage: dict[str, JsonValue] | None = None,
    ) -> None:
        """Close a run with its report."""
        async with self._db.transaction() as session:
            stmt = select(RunLogRow).where(
                RunLogRow.member_id == self.member_id, RunLogRow.id == run_id
            )
            row = (await session.execute(stmt)).scalar_one_or_none()
            if row is None:
                msg = f"no run {run_id!r}"
                raise NotFound(msg)
            row.status, row.ended_at = status, utc_now()
            row.summary, row.usage = dict(summary or {}), dict(usage or {})

    async def recent(self, *, limit: int = 20) -> list[dict[str, Any]]:
        """The newest runs as plain dicts."""
        stmt = (
            select(RunLogRow)
            .where(RunLogRow.member_id == self.member_id)
            .order_by(RunLogRow.started_at.desc())
            .limit(max(1, min(limit, 500)))
        )
        async with self._db.session() as session:
            rows = (await session.execute(stmt)).scalars().all()
        return [
            {
                "id": r.id,
                "module": r.module,
                "status": r.status,
                "summary": r.summary,
                "usage": r.usage,
                "started_at": r.started_at,
                "ended_at": r.ended_at,
            }
            for r in rows
        ]


# --------------------------------------------------------------------------- scope


class MemberScope:
    """Every repository bound to one member (TM2). Use ``Store.for_member(id)``."""

    def __init__(self, db: Database, member_id: str) -> None:
        self.member_id = _check_member(member_id)
        self.settings = SettingsRepository(db, member_id)
        self.profiles = ProfileRepository(db, member_id)
        self.qa = QaRepository(db, member_id)
        self.contacts = ContactRepository(db, member_id)
        self.suppressions = SuppressionRepository(db, member_id)
        self.outreach = OutreachRepository(db, member_id)
        self.portal_accounts = PortalAccountRepository(db, member_id)
        self.inbox = InboxRepository(db, member_id)
        self.applications = ApplicationRepository(db, member_id)
        self.evidence = EvidenceRepository(db, member_id)
        self.runs = RunLogRepository(db, member_id)
