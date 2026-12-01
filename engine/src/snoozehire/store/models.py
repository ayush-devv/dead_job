"""SQLAlchemy 2 models for the ADR-0009 entities (E1, X8, R1, C10, ON11, TM2, IN4, SEC1).

Design rules:

* **Every table carries** ``member_id`` and every repository query filters on it (TM2).
  Global rows (the global kill switch, shared adapter status) use NULL ``member_id``.
* Enums are stored as plain strings so a new contract enum value never needs a
  migration; the contracts validate them on the way out.
* Rich contract objects are stored as JSON (``model_dump(mode="json")``) next to a few
  indexed columns used for filtering and uniqueness.
* **Exactly-once is enforced by the database** (R1, H2): idempotency keys are primary
  keys, outreach Message-IDs and inbox external IDs are unique.
* Unique keys never contain NULL (SQL treats NULLs as distinct). "No value" is the
  sentinel :data:`NONE` (``""``) and "all modules" / "global" is :data:`ALL` (``"*"``).

Schema changes need an Alembic revision in ``engine/alembic/versions`` (IN4).
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import (
    JSON,
    Boolean,
    Float,
    ForeignKey,
    Index,
    Integer,
    LargeBinary,
    MetaData,
    String,
    Text,
    UniqueConstraint,
    true,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from snoozehire.contracts._base import utc_now

from .types import UtcDateTime

__all__ = [
    "ALL",
    "NONE",
    "ActionItemRow",
    "AdapterStatusRow",
    "ApplicationRow",
    "AuditLogRow",
    "AuthorizationRow",
    "Base",
    "BudgetCounterRow",
    "BudgetLedgerRow",
    "CollectorPostRow",
    "ContactRow",
    "EvidenceRow",
    "FactBankItemRow",
    "FactBankVersionRow",
    "IdempotencyKeyRow",
    "InboxEventRow",
    "InboxThreadRow",
    "KillSwitchRow",
    "LifecycleEventRow",
    "MemberKeyRow",
    "MemberLockRow",
    "MemberRow",
    "MemberSettingsRow",
    "NotificationRow",
    "OpportunityRow",
    "OpportunitySourceRow",
    "OutreachMessageRow",
    "OutreachReplySeenRow",
    "PauseRow",
    "PortalAccountRow",
    "ProfileRow",
    "ProposedAdapterRow",
    "ResumeTrackRow",
    "RunLogRow",
    "ScoreIterationRow",
    "SecretRow",
    "SignalCounterRow",
    "StandingAnswerRow",
    "SuppressionRow",
    "UsageRecordRow",
]

NONE = ""
"""Sentinel for "no value" inside unique keys (no subject, no period, no country)."""

ALL = "*"
"""Sentinel for "every module" (pauses) and "every member" (the global kill switch)."""

NAMING_CONVENTION = {
    "ix": "ix_%(table_name)s_%(column_0_N_name)s",
    "uq": "uq_%(table_name)s_%(column_0_N_name)s",
    "ck": "ck_%(table_name)s_%(constraint_name)s",
    "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
    "pk": "pk_%(table_name)s",
}

_ID = 128
_KEY = 256
_NAME = 512


def _member(*, nullable: bool = False, index: bool = True) -> Mapped[Any]:
    return mapped_column(String(_ID), nullable=nullable, index=index)


def _now() -> Mapped[datetime]:
    return mapped_column(UtcDateTime(), nullable=False, default=utc_now)


def _json(*, nullable: bool = False) -> Mapped[Any]:
    if nullable:
        return mapped_column(JSON, nullable=True)
    return mapped_column(JSON, nullable=False, default=dict)


class Base(DeclarativeBase):
    """Declarative base with a stable constraint naming convention (needed by Alembic
    batch migrations on SQLite)."""

    metadata = MetaData(naming_convention=NAMING_CONVENTION)


# --------------------------------------------------------------------------- members (TM2)


class MemberRow(Base):
    """A team member, or the single ``local`` member in laptop mode (TM2, TM6)."""

    __tablename__ = "members"

    member_id: Mapped[str] = mapped_column(String(_ID), primary_key=True)
    display_name: Mapped[str] = mapped_column(String(_KEY), nullable=False)
    role: Mapped[str] = mapped_column(String(16), nullable=False, default="member")
    active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    tailscale_login: Mapped[str | None] = mapped_column(String(_KEY), nullable=True, unique=True)
    created_at: Mapped[datetime] = _now()
    updated_at: Mapped[datetime] = _now()


class MemberLockRow(Base):
    """Per-member write lock: the first statement of every policy or upsert transaction
    bumps ``seq``, which takes the SQLite write lock (or a Postgres row lock) before any
    read, so check-then-write sequences are serialised per member (R1, S1)."""

    __tablename__ = "member_locks"

    member_id: Mapped[str] = mapped_column(String(_ID), primary_key=True)
    seq: Mapped[int] = mapped_column(Integer, nullable=False, default=0)


class MemberSettingsRow(Base):
    """The member's last validated config snapshot (G1)."""

    __tablename__ = "member_settings"

    member_id: Mapped[str] = mapped_column(String(_ID), primary_key=True)
    schema_version: Mapped[int] = mapped_column(Integer, nullable=False)
    config: Mapped[dict[str, Any]] = _json()
    updated_at: Mapped[datetime] = _now()


# --------------------------------------------------------------------------- profile (ON11)


class ProfileRow(Base):
    """One version of a member's profile (ON11)."""

    __tablename__ = "profiles"
    __table_args__ = (UniqueConstraint("member_id", "version"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    member_id: Mapped[str] = _member()
    version: Mapped[int] = mapped_column(Integer, nullable=False)
    data: Mapped[dict[str, Any]] = _json()
    created_at: Mapped[datetime] = _now()


class FactBankVersionRow(Base):
    """One immutable fact-bank version (ON2, ON11, C10 provenance)."""

    __tablename__ = "fact_bank_versions"
    __table_args__ = (UniqueConstraint("member_id", "version"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    member_id: Mapped[str] = _member()
    version: Mapped[int] = mapped_column(Integer, nullable=False)
    data: Mapped[dict[str, Any]] = _json()
    created_at: Mapped[datetime] = _now()


class FactBankItemRow(Base):
    """One fact-bank item of one version, for lookups by item ID (ON2, C3)."""

    __tablename__ = "fact_bank_items"
    __table_args__ = (UniqueConstraint("member_id", "version", "item_id"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    member_id: Mapped[str] = _member()
    version: Mapped[int] = mapped_column(Integer, nullable=False)
    item_id: Mapped[str] = mapped_column(String(_ID), nullable=False)
    kind: Mapped[str] = mapped_column(String(32), nullable=False)
    text: Mapped[str] = mapped_column(Text, nullable=False)
    data: Mapped[dict[str, Any]] = _json()


class StandingAnswerRow(Base):
    """One Q&A-bank entry or standing answer (BF10, ON3). ``country`` is NONE when the
    answer applies everywhere."""

    __tablename__ = "standing_answers"
    __table_args__ = (UniqueConstraint("member_id", "key", "country"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    member_id: Mapped[str] = _member()
    key: Mapped[str] = mapped_column(String(_NAME), nullable=False)
    country: Mapped[str] = mapped_column(String(2), nullable=False, default=NONE)
    data: Mapped[dict[str, Any]] = _json()
    times_used: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    created_at: Mapped[datetime] = _now()
    updated_at: Mapped[datetime] = _now()


class ResumeTrackRow(Base):
    """A resume track (e.g. backend, ML) of a member (ON5)."""

    __tablename__ = "resume_tracks"
    __table_args__ = (UniqueConstraint("member_id", "name"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    member_id: Mapped[str] = _member()
    name: Mapped[str] = mapped_column(String(_KEY), nullable=False)
    data: Mapped[dict[str, Any]] = _json()
    created_at: Mapped[datetime] = _now()
    updated_at: Mapped[datetime] = _now()


# --------------------------------------------------------------------------- opportunities (E1, X8)


class OpportunityRow(Base):
    """The single per-member record of one job (E1, E2, X8)."""

    __tablename__ = "opportunities"
    __table_args__ = (
        Index(None, "member_id", "identity_company"),
        Index(None, "member_id", "state"),
        Index(None, "member_id", "created_at"),
    )

    id: Mapped[str] = mapped_column(String(_ID), primary_key=True)
    member_id: Mapped[str] = _member(index=False)
    state: Mapped[str] = mapped_column(String(32), nullable=False)
    park_reason: Mapped[str | None] = mapped_column(String(32), nullable=True)
    parked: Mapped[dict[str, Any] | None] = _json(nullable=True)
    screening: Mapped[dict[str, Any] | None] = _json(nullable=True)
    identity: Mapped[dict[str, Any]] = _json()
    identity_company: Mapped[str] = mapped_column(String(_NAME), nullable=False)
    identity_title: Mapped[str] = mapped_column(String(_NAME), nullable=False)
    identity_requisition: Mapped[str | None] = mapped_column(String(_KEY), nullable=True)
    identity_version: Mapped[int] = mapped_column(Integer, nullable=False)
    posting: Mapped[dict[str, Any]] = _json()
    ats_score: Mapped[float | None] = mapped_column(Float, nullable=True)
    resume_sha256: Mapped[str | None] = mapped_column(String(64), nullable=True)
    fact_bank_version: Mapped[int | None] = mapped_column(Integer, nullable=True)
    applied_at: Mapped[datetime | None] = mapped_column(UtcDateTime(), nullable=True)
    last_signal_at: Mapped[datetime | None] = mapped_column(UtcDateTime(), nullable=True)
    next_action: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = _now()
    updated_at: Mapped[datetime] = _now()


class OpportunitySourceRow(Base):
    """One sighting of an opportunity in one source (X1, X8). ``source_key`` is unique per
    member, so one source job ID can never map to two opportunities."""

    __tablename__ = "opportunity_sources"
    __table_args__ = (UniqueConstraint("member_id", "source_key"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    member_id: Mapped[str] = _member()
    opportunity_id: Mapped[str] = mapped_column(
        String(_ID), ForeignKey("opportunities.id", ondelete="CASCADE"), nullable=False, index=True
    )
    source: Mapped[str] = mapped_column(String(32), nullable=False)
    source_job_id: Mapped[str | None] = mapped_column(String(_KEY), nullable=True)
    source_key: Mapped[str | None] = mapped_column(String(300), nullable=True)
    url: Mapped[str | None] = mapped_column(Text, nullable=True)
    seen_at: Mapped[datetime] = _now()


class LifecycleEventRow(Base):
    """One lifecycle move with its reason (E2, PR-6)."""

    __tablename__ = "lifecycle_events"
    __table_args__ = (Index(None, "member_id", "opportunity_id"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    member_id: Mapped[str] = _member(index=False)
    opportunity_id: Mapped[str] = mapped_column(
        String(_ID), ForeignKey("opportunities.id", ondelete="CASCADE"), nullable=False
    )
    from_state: Mapped[str] = mapped_column(String(32), nullable=False)
    to_state: Mapped[str] = mapped_column(String(32), nullable=False)
    reason: Mapped[str] = mapped_column(Text, nullable=False, default="")
    actor: Mapped[str] = mapped_column(String(_KEY), nullable=False)
    at: Mapped[datetime] = _now()


class ApplicationRow(Base):
    """The application of one opportunity: key, fact-bank version, artifact (R1, C10)."""

    __tablename__ = "applications"
    __table_args__ = (UniqueConstraint("member_id", "opportunity_id"),)

    id: Mapped[str] = mapped_column(String(_ID), primary_key=True)
    member_id: Mapped[str] = _member()
    opportunity_id: Mapped[str] = mapped_column(
        String(_ID), ForeignKey("opportunities.id", ondelete="CASCADE"), nullable=False
    )
    idempotency_key: Mapped[str | None] = mapped_column(String(_KEY), nullable=True, unique=True)
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="prepared")
    fact_bank_version: Mapped[int | None] = mapped_column(Integer, nullable=True)
    resume_sha256: Mapped[str | None] = mapped_column(String(64), nullable=True)
    resume_path: Mapped[str | None] = mapped_column(Text, nullable=True)
    answers: Mapped[dict[str, Any]] = _json()
    provenance: Mapped[dict[str, Any] | None] = _json(nullable=True)
    created_at: Mapped[datetime] = _now()
    submitted_at: Mapped[datetime | None] = mapped_column(UtcDateTime(), nullable=True)


class ScoreIterationRow(Base):
    """One round of the tailor/scan loop (C5-C7, C10)."""

    __tablename__ = "score_iterations"
    __table_args__ = (UniqueConstraint("application_id", "iteration"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    member_id: Mapped[str] = _member()
    application_id: Mapped[str] = mapped_column(
        String(_ID), ForeignKey("applications.id", ondelete="CASCADE"), nullable=False
    )
    iteration: Mapped[int] = mapped_column(Integer, nullable=False)
    ats_score: Mapped[float] = mapped_column(Float, nullable=False)
    combined_score: Mapped[float | None] = mapped_column(Float, nullable=True)
    data: Mapped[dict[str, Any]] = _json()
    created_at: Mapped[datetime] = _now()


class EvidenceRow(Base):
    """A reference to an evidence file in the member's directory (BF3, PV6)."""

    __tablename__ = "evidence"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    member_id: Mapped[str] = _member()
    opportunity_id: Mapped[str | None] = mapped_column(
        String(_ID), ForeignKey("opportunities.id", ondelete="CASCADE"), nullable=True
    )
    kind: Mapped[str] = mapped_column(String(32), nullable=False)
    path: Mapped[str] = mapped_column(Text, nullable=False)
    sha256: Mapped[str | None] = mapped_column(String(64), nullable=True)
    label: Mapped[str] = mapped_column(String(_NAME), nullable=False, default="")
    masked: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    captured_at: Mapped[datetime] = _now()
    expires_at: Mapped[datetime | None] = mapped_column(UtcDateTime(), nullable=True)


# --------------------------------------------------------------------------- outreach (O1-O7)


class ContactRow(Base):
    """A person to contact, with verification status (O1, O2, BF24)."""

    __tablename__ = "contacts"
    __table_args__ = (UniqueConstraint("member_id", "email"),)

    id: Mapped[str] = mapped_column(String(_ID), primary_key=True)
    member_id: Mapped[str] = _member()
    email: Mapped[str] = mapped_column(String(320), nullable=False)
    name: Mapped[str] = mapped_column(String(_KEY), nullable=False, default="")
    company: Mapped[str] = mapped_column(String(_NAME), nullable=False, default="")
    verification: Mapped[str] = mapped_column(String(32), nullable=False, default="unknown")
    allowlisted: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    source: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    data: Mapped[dict[str, Any]] = _json()
    created_at: Mapped[datetime] = _now()
    updated_at: Mapped[datetime] = _now()


class OutreachMessageRow(Base):
    """One outgoing email with its deterministic Message-ID (O4, R1, ADR-0006)."""

    __tablename__ = "outreach_messages"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    member_id: Mapped[str] = _member()
    contact_id: Mapped[str | None] = mapped_column(
        String(_ID), ForeignKey("contacts.id", ondelete="SET NULL"), nullable=True
    )
    opportunity_id: Mapped[str | None] = mapped_column(String(_ID), nullable=True)
    campaign: Mapped[str] = mapped_column(String(_KEY), nullable=False)
    sequence: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    message_id: Mapped[str] = mapped_column(String(_KEY), nullable=False, unique=True)
    idempotency_key: Mapped[str] = mapped_column(String(_KEY), nullable=False, unique=True)
    status: Mapped[str] = mapped_column(String(32), nullable=False)
    subject: Mapped[str] = mapped_column(String(_KEY), nullable=False, default="")
    sent_at: Mapped[datetime | None] = mapped_column(UtcDateTime(), nullable=True)
    bounced_at: Mapped[datetime | None] = mapped_column(UtcDateTime(), nullable=True)
    replied_at: Mapped[datetime | None] = mapped_column(UtcDateTime(), nullable=True)
    created_at: Mapped[datetime] = _now()
    data: Mapped[dict[str, Any] | None] = _json(nullable=True)
    """The whole outreach message (recipient, body, follow-up due, reply class...)."""


class OutreachReplySeenRow(Base):
    """An incoming reply the outreach reply processor already handled (O6, BF23)."""

    __tablename__ = "outreach_replies_seen"
    __table_args__ = (UniqueConstraint("member_id", "message_id"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    member_id: Mapped[str] = _member()
    message_id: Mapped[str] = mapped_column(String(_KEY), nullable=False)
    seen_at: Mapped[datetime] = _now()


class SuppressionRow(Base):
    """An address or domain that must never be emailed again (O6, S6)."""

    __tablename__ = "suppressions"
    __table_args__ = (UniqueConstraint("member_id", "address"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    member_id: Mapped[str] = _member()
    address: Mapped[str] = mapped_column(String(320), nullable=False)
    reason: Mapped[str] = mapped_column(String(_KEY), nullable=False, default="")
    created_at: Mapped[datetime] = _now()


# --------------------------------------------------------------------------- inbox (E3-E5)


class InboxEventRow(Base):
    """One classified email or LinkedIn message, unique per external ID (E3, E4)."""

    __tablename__ = "inbox_events"
    __table_args__ = (UniqueConstraint("member_id", "channel", "external_id"),)

    id: Mapped[str] = mapped_column(String(_ID), primary_key=True)
    member_id: Mapped[str] = _member()
    channel: Mapped[str] = mapped_column(String(32), nullable=False)
    external_id: Mapped[str] = mapped_column(String(_NAME), nullable=False)
    thread_id: Mapped[str | None] = mapped_column(String(_NAME), nullable=True)
    classification: Mapped[str | None] = mapped_column(String(32), nullable=True)
    opportunity_id: Mapped[str | None] = mapped_column(String(_ID), nullable=True)
    received_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)
    data: Mapped[dict[str, Any]] = _json()
    created_at: Mapped[datetime] = _now()


class ActionItemRow(Base):
    """A member to-do pulled from a message, with an optional deadline (E5)."""

    __tablename__ = "action_items"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    member_id: Mapped[str] = _member()
    inbox_event_id: Mapped[str | None] = mapped_column(
        String(_ID), ForeignKey("inbox_events.id", ondelete="CASCADE"), nullable=True
    )
    opportunity_id: Mapped[str | None] = mapped_column(String(_ID), nullable=True)
    kind: Mapped[str] = mapped_column(String(32), nullable=False)
    title: Mapped[str] = mapped_column(Text, nullable=False)
    deadline: Mapped[datetime | None] = mapped_column(UtcDateTime(), nullable=True)
    done: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    data: Mapped[dict[str, Any]] = _json()
    created_at: Mapped[datetime] = _now()


class InboxThreadRow(Base):
    """What the LinkedIn inbox reader last saw in one thread (dedup by thread, E4)."""

    __tablename__ = "inbox_threads"
    __table_args__ = (UniqueConstraint("member_id", "thread_id"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    member_id: Mapped[str] = _member()
    thread_id: Mapped[str] = mapped_column(String(_NAME), nullable=False)
    digest: Mapped[str] = mapped_column(String(_KEY), nullable=False)
    checked_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)
    data: Mapped[dict[str, Any]] = _json()


# --------------------------------------------------------------------------- collector (D4)


class CollectorPostRow(Base):
    """One LinkedIn post the collector saw, with its routing decision (D4); the whole
    post record (author, text, assessment, decision) is in ``data``."""

    __tablename__ = "collector_posts"
    __table_args__ = (UniqueConstraint("member_id", "post_id"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    member_id: Mapped[str] = _member()
    post_id: Mapped[str] = mapped_column(String(_KEY), nullable=False)
    opportunity_id: Mapped[str | None] = mapped_column(String(_ID), nullable=True, index=True)
    last_seen_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)
    data: Mapped[dict[str, Any]] = _json()


# --------------------------------------------------------------------------- notifications (E6)


class NotificationRow(Base):
    """One notification on one channel with its delivery outcome (E6, ADR-0008); the
    console's Needs attention alerts and the per-channel dedupe read these rows."""

    __tablename__ = "notification_log"  # "notifications" is DBOS's own table

    id: Mapped[str] = mapped_column(String(_ID), primary_key=True)
    member_id: Mapped[str] = _member()
    channel: Mapped[str] = mapped_column(String(64), nullable=False)
    delivered: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    dismissed: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    dedupe_key: Mapped[str | None] = mapped_column(String(_KEY), nullable=True)
    at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)
    data: Mapped[dict[str, Any]] = _json()


# --------------------------------------------------------------------------- policy (S1, S6, T7, H7)


class BudgetCounterRow(Base):
    """A cap or budget counter (S1, S6, T4, T7, A8, O7, BF4).

    ``period`` is the member's local date for DAY budgets and NONE otherwise; ``subject``
    is the opportunity, form, run or normalised company (NONE for DAY budgets).
    ``window_start`` starts the cooldown window of COMPANY budgets (A8)."""

    __tablename__ = "budget_counters"
    __table_args__ = (UniqueConstraint("member_id", "kind", "period", "subject"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    member_id: Mapped[str] = _member()
    kind: Mapped[str] = mapped_column(String(64), nullable=False)
    period: Mapped[str] = mapped_column(String(32), nullable=False, default=NONE)
    subject: Mapped[str] = mapped_column(String(_NAME), nullable=False, default=NONE)
    used: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    window_start: Mapped[datetime | None] = mapped_column(UtcDateTime(), nullable=True)
    updated_at: Mapped[datetime] = _now()


class BudgetLedgerRow(Base):
    """Every charge, so refunds use what was really charged, not what a caller claims."""

    __tablename__ = "budget_ledger"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    member_id: Mapped[str] = _member()
    authorization_id: Mapped[str | None] = mapped_column(String(_ID), nullable=True, index=True)
    kind: Mapped[str] = mapped_column(String(64), nullable=False)
    period: Mapped[str] = mapped_column(String(32), nullable=False, default=NONE)
    subject: Mapped[str] = mapped_column(String(_NAME), nullable=False, default=NONE)
    amount: Mapped[float] = mapped_column(Float, nullable=False)
    refunded: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    at: Mapped[datetime] = _now()


class IdempotencyKeyRow(Base):
    """A reserved or consumed idempotency key; the primary key makes duplicates
    impossible (R1, H2, H3)."""

    __tablename__ = "idempotency_keys"

    key: Mapped[str] = mapped_column(String(_KEY), primary_key=True)
    member_id: Mapped[str] = _member()
    kind: Mapped[str] = mapped_column(String(32), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    authorization_id: Mapped[str] = mapped_column(String(_ID), nullable=False)
    opportunity_id: Mapped[str | None] = mapped_column(String(_ID), nullable=True)
    created_at: Mapped[datetime] = _now()
    completed_at: Mapped[datetime | None] = mapped_column(UtcDateTime(), nullable=True)


class AuthorizationRow(Base):
    """A granted side effect and how it ended (PR-6)."""

    __tablename__ = "authorizations"

    id: Mapped[str] = mapped_column(String(_ID), primary_key=True)
    member_id: Mapped[str] = _member()
    kind: Mapped[str] = mapped_column(String(32), nullable=False)
    module: Mapped[str] = mapped_column(String(32), nullable=False)
    opportunity_id: Mapped[str | None] = mapped_column(String(_ID), nullable=True)
    idempotency_key: Mapped[str | None] = mapped_column(String(_KEY), nullable=True)
    request: Mapped[dict[str, Any]] = _json()
    outcome: Mapped[str | None] = mapped_column(String(16), nullable=True)
    granted_at: Mapped[datetime] = _now()
    completed_at: Mapped[datetime | None] = mapped_column(UtcDateTime(), nullable=True)


class PauseRow(Base):
    """A paused module (``module`` is ALL for every module) of a member (H7)."""

    __tablename__ = "pauses"
    __table_args__ = (UniqueConstraint("member_id", "module"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    member_id: Mapped[str] = _member()
    module: Mapped[str] = mapped_column(String(32), nullable=False)
    reason: Mapped[str] = mapped_column(String(32), nullable=False)
    detail: Mapped[str] = mapped_column(Text, nullable=False, default="")
    until: Mapped[datetime | None] = mapped_column(UtcDateTime(), nullable=True)
    created_at: Mapped[datetime] = _now()


class KillSwitchRow(Base):
    """Kill switch state; ``scope`` is ALL for the global switch or a member ID (H7)."""

    __tablename__ = "kill_switches"

    scope: Mapped[str] = mapped_column(String(_ID), primary_key=True)
    member_id: Mapped[str | None] = _member(nullable=True)
    engaged: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    reason: Mapped[str] = mapped_column(Text, nullable=False, default="")
    actor: Mapped[str] = mapped_column(String(_KEY), nullable=False, default="")
    changed_at: Mapped[datetime] = _now()


class SignalCounterRow(Base):
    """Inputs of the auto-pause triggers: sends, bounces, adapter failures (H7, S6, R4)."""

    __tablename__ = "signal_counters"
    __table_args__ = (UniqueConstraint("member_id", "signal", "subject", "period"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    member_id: Mapped[str] = _member()
    signal: Mapped[str] = mapped_column(String(64), nullable=False)
    subject: Mapped[str] = mapped_column(String(_KEY), nullable=False, default=NONE)
    period: Mapped[str] = mapped_column(String(32), nullable=False, default=NONE)
    count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    updated_at: Mapped[datetime] = _now()


class UsageRecordRow(Base):
    """Model usage of one step, for cost visibility (T4, T7)."""

    __tablename__ = "usage_records"
    __table_args__ = (Index(None, "member_id", "opportunity_id"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    member_id: Mapped[str] = _member(index=False)
    opportunity_id: Mapped[str | None] = mapped_column(String(_ID), nullable=True)
    turns: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    input_tokens: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    output_tokens: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    cache_read_input_tokens: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    cache_creation_input_tokens: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    cost_usd: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    duration_ms: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    at: Mapped[datetime] = _now()


# --------------------------------------------------------------------------- vault (SEC1)


class PortalAccountRow(Base):
    """host -> account; the password lives in the vault (BF4, B3, B5)."""

    __tablename__ = "portal_accounts"
    __table_args__ = (UniqueConstraint("member_id", "host"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    member_id: Mapped[str] = _member()
    host: Mapped[str] = mapped_column(String(253), nullable=False)
    username: Mapped[str | None] = mapped_column(String(_KEY), nullable=True)
    email: Mapped[str | None] = mapped_column(String(320), nullable=True)
    password_secret: Mapped[str] = mapped_column(String(_KEY), nullable=False)
    created_by_engine: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    confirmed: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default=true()
    )
    """False for an engine-made account until the site confirmed it (B3, migration 0004)."""
    created_at: Mapped[datetime] = _now()


class MemberKeyRow(Base):
    """A member's data key, wrapped by the key-encryption key (ADR-0007)."""

    __tablename__ = "member_keys"

    member_id: Mapped[str] = mapped_column(String(_ID), primary_key=True)
    wrapped_key: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    nonce: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    kek_id: Mapped[str] = mapped_column(String(32), nullable=False)
    created_at: Mapped[datetime] = _now()


class SecretRow(Base):
    """One encrypted secret: ciphertext only, never plain text (SEC1, ADR-0007)."""

    __tablename__ = "secrets"
    __table_args__ = (UniqueConstraint("member_id", "name"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    member_id: Mapped[str] = _member()
    name: Mapped[str] = mapped_column(String(_KEY), nullable=False)
    ciphertext: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    nonce: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    created_at: Mapped[datetime] = _now()
    updated_at: Mapped[datetime] = _now()


# --------------------------------------------------------------------------- adapters, runs, audit


class AdapterStatusRow(Base):
    """Health of one adapter for the status matrix (R4). NULL ``member_id`` = shared."""

    __tablename__ = "adapter_status"

    name: Mapped[str] = mapped_column(String(_KEY), primary_key=True)
    member_id: Mapped[str | None] = _member(nullable=True)
    portal: Mapped[str] = mapped_column(String(32), nullable=False, default="unknown")
    version: Mapped[str] = mapped_column(String(32), nullable=False, default="")
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="ok")
    consecutive_failures: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    updated_at: Mapped[datetime] = _now()


class ProposedAdapterRow(Base):
    """A learning-loop proposal awaiting review; never self-applied (X6, ADR-0007)."""

    __tablename__ = "proposed_adapters"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    member_id: Mapped[str] = _member()
    portal: Mapped[str] = mapped_column(String(32), nullable=False)
    host: Mapped[str] = mapped_column(String(253), nullable=False)
    diff_path: Mapped[str] = mapped_column(Text, nullable=False)
    summary: Mapped[str] = mapped_column(Text, nullable=False, default="")
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="proposed")
    created_at: Mapped[datetime] = _now()


class RunLogRow(Base):
    """One scheduled or manual run and its report (H5, T4)."""

    __tablename__ = "run_logs"

    id: Mapped[str] = mapped_column(String(_ID), primary_key=True)
    member_id: Mapped[str] = _member()
    module: Mapped[str] = mapped_column(String(32), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="running")
    summary: Mapped[dict[str, Any]] = _json()
    usage: Mapped[dict[str, Any]] = _json()
    started_at: Mapped[datetime] = _now()
    ended_at: Mapped[datetime | None] = mapped_column(UtcDateTime(), nullable=True)


class AuditLogRow(Base):
    """Append-only audit log (PR-6, H5, SEC4). Never holds secrets (SEC1)."""

    __tablename__ = "audit_log"
    __table_args__ = (Index(None, "member_id", "at"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    member_id: Mapped[str | None] = _member(nullable=True, index=False)
    actor: Mapped[str] = mapped_column(String(_KEY), nullable=False)
    action: Mapped[str] = mapped_column(String(_KEY), nullable=False)
    target: Mapped[str] = mapped_column(Text, nullable=False, default="")
    outcome: Mapped[str] = mapped_column(String(_KEY), nullable=False, default="")
    reason: Mapped[str] = mapped_column(Text, nullable=False, default="")
    details: Mapped[dict[str, Any]] = _json()
    at: Mapped[datetime] = _now()
