"""Connector contracts: mail, notifiers, sheet sync and the secret store (X3, M1, M3, M4,
B4, BF4, E3-E7, O4, O6, SEC1, ADR-0006, ADR-0007, ADR-0008).

* :class:`MailConnector`: Gmail over IMAP/SMTP with an app password (ADR-0006). The
  engine scopes every read itself: OTPs by sender and time window, at most two reads
  (BF4); the monitor uses ``BODY.PEEK`` and never marks mail read (M4).
* :class:`Notifier`: WhatsApp Cloud API, email digest and others (E6, X3).
* :class:`SheetSync`: one-way sync of the monitoring sheet (E7, ADR-0008).
* :class:`SecretStore`: the vault (SEC1, ADR-0007). Secrets are :class:`SecretStr` so
  they never show up in ``repr``, logs or model prompts.
"""

from __future__ import annotations

import hashlib
from collections.abc import Sequence
from enum import StrEnum
from typing import Protocol, Self, runtime_checkable

from pydantic import AwareDatetime, EmailStr, Field, SecretStr, model_validator

from ._base import ContractModel, FrozenContractModel, Identifier, MemberId, OpportunityId, utc_now
from .jobs import LifecycleState, ParkReason
from .policy import IdempotencyKey
from .tools import OtpKind, SendStatus

__all__ = [
    "GLOBAL_PROBE_MEMBER",
    "NOTICE_SUBJECT_PREFIX",
    "RESERVED_MEMBER_IDS",
    "SERVER_SECRETS_OWNER",
    "SHEET_COLUMNS",
    "ActionItem",
    "ActionItemKind",
    "ConnectorHealth",
    "InboxChannel",
    "InboxEvent",
    "InboxEventStore",
    "MailConnector",
    "MailFilter",
    "MailMessage",
    "MessageClass",
    "Notification",
    "NotificationKind",
    "Notifier",
    "NotifyResult",
    "OtpRequest",
    "OtpResult",
    "OutgoingEmail",
    "PortalAccount",
    "Priority",
    "SecretRef",
    "SecretStore",
    "SendResult",
    "SheetRow",
    "SheetSync",
    "SyncResult",
    "deterministic_message_id",
    "is_own_notice",
    "is_reserved_member_id",
]


# --------------------------------------------------------------------------- secrets (SEC1)


SERVER_SECRETS_OWNER = "snoozehire-server"
"""The vault owner of server-wide secrets (WhatsApp business token and app secret,
Google service-account key). Never a member ID."""

GLOBAL_PROBE_MEMBER = "snoozehire-global-probe"
"""Kept reserved for older admin code that probed the global kill switch with it;
use :meth:`snoozehire.contracts.policy.KillSwitch.state` instead."""

RESERVED_MEMBER_IDS: frozenset[str] = frozenset({SERVER_SECRETS_OWNER, GLOBAL_PROBE_MEMBER})
"""IDs the engine uses itself; every module refuses them as member IDs (TM6, TM9, SEC1)."""


def is_reserved_member_id(member_id: str) -> bool:
    """True for an ID reserved by the engine (case-insensitive)."""
    return member_id.strip().lower() in RESERVED_MEMBER_IDS


class SecretRef(FrozenContractModel, frozen=True):
    """A pointer to one member secret in the vault, e.g. ``mail/app_password``,
    ``portal/greenhouse.io/password`` or ``claude/token`` (SEC1, TM3, BF4)."""

    member_id: MemberId
    name: str = Field(min_length=1, max_length=256, pattern=r"^[a-z0-9][a-z0-9._/-]*$")

    @property
    def uri(self) -> str:
        """``vault://<member>/<name>``, safe to log."""
        return f"vault://{self.member_id}/{self.name}"


@runtime_checkable
class SecretStore(Protocol):
    """Envelope-encrypted secret storage (ADR-0007); ``keyring`` backend on laptops.

    Values are decrypted only inside the member's job process and never logged,
    returned to a model or written to plain files (SEC1).
    """

    async def get(self, ref: SecretRef) -> SecretStr:
        """Return the secret or raise :class:`~snoozehire.contracts.errors.SecretUnavailable`."""
        ...

    async def put(self, ref: SecretRef, value: SecretStr) -> None:
        """Store or replace the secret."""
        ...

    async def delete(self, ref: SecretRef) -> None:
        """Remove the secret (PV4)."""
        ...

    async def exists(self, ref: SecretRef) -> bool:
        """True when the secret is stored."""
        ...


class PortalAccount(ContractModel):
    """One portal account of a member: host -> account, password in the vault (BF4, B3, B5)."""

    member_id: MemberId
    host: str = Field(min_length=1, max_length=253)
    username: str | None = None
    email: EmailStr | None = None
    password_ref: SecretRef
    created_by_engine: bool = False
    confirmed: bool = Field(
        default=True,
        description=(
            "False for an account the engine made up (B3) until the site confirmed it: a "
            "code it sent to the member's mailbox was entered, or an application through "
            "it was confirmed. Until then the run is told to create it, not sign in."
        ),
    )
    created_at: AwareDatetime = Field(default_factory=utc_now)


class ConnectorHealth(ContractModel):
    """Result of a connector health check, used by ``doctor`` (ON7, TM3)."""

    name: str
    ok: bool
    detail: str = ""
    checked_at: AwareDatetime = Field(default_factory=utc_now)


# --------------------------------------------------------------------------- mail (M1-M4, B4)


NOTICE_SUBJECT_PREFIX = "[SnoozeHire]"
"""Starts the subject of every email SnoozeHire sends the member about itself (alerts and
the digest). They land in the member's own inbox, so every mail reader must skip mail
carrying it, or each alert would be read back as job mail and alerted again."""


def is_own_notice(subject: str) -> bool:
    """True for SnoozeHire's own notice, also when replied to or forwarded."""
    return NOTICE_SUBJECT_PREFIX.lower() in subject.lower()


class OtpRequest(ContractModel):
    """A scoped OTP fetch: expected sender, short window, at most 2 reads (B4, BF4)."""

    member_id: MemberId
    opportunity_id: OpportunityId
    sender_domains: list[str] = Field(min_length=1)
    sender_names: list[str] = Field(
        default_factory=list,
        description=(
            "Compact employer names: mail from a domain named exactly so "
            "('acmeglobal' -> acmeglobal.com) also counts, for portals that send from "
            "the employer's own domain (Oracle Recruiting Cloud)."
        ),
    )
    requested_at: AwareDatetime
    window_seconds: int = Field(default=300, ge=30, le=900)
    max_reads: int = Field(default=2, ge=1, le=2)
    kind: OtpKind = OtpKind.CODE
    form_id: str = Field(default="", description="Which form asked, for the per-form budget.")


class OtpResult(ContractModel):
    """The fetched OTP. ``code`` and ``link`` are secrets: the engine types them, they are
    never logged or returned to a model (SEC1, B4)."""

    found: bool
    code: SecretStr | None = None
    link: SecretStr | None = None
    reads_used: int = Field(ge=0, le=2)
    message_id: str | None = None

    @model_validator(mode="after")
    def _found_has_value(self) -> Self:
        if self.found and self.code is None and self.link is None:
            msg = "a found OTP needs a code or a link"
            raise ValueError(msg)
        return self


class MailFilter(ContractModel):
    """Which job-related mail the monitor fetches (E3, M4).

    The match lists are alternatives (OR): a message is fetched when its sender is one
    of ``sender_addresses``, or its sender's domain is (a subdomain of) one of
    ``sender_domains``, or its subject contains one of ``subject_keywords``. Empty lists
    add nothing; ``since`` and ``max_messages`` always apply.
    """

    since: AwareDatetime
    sender_addresses: list[str] = Field(default_factory=list[str])
    sender_domains: list[str] = Field(default_factory=list[str])
    subject_keywords: list[str] = Field(default_factory=list[str])
    max_messages: int = Field(default=200, ge=1, le=5000)


class MailMessage(ContractModel):
    """One fetched email. ``text`` and ``html`` are untrusted (S3)."""

    message_id: str
    thread_id: str | None = None
    from_address: str
    from_name: str = ""
    to: list[str] = Field(default_factory=list[str])
    subject: str = ""
    received_at: AwareDatetime
    text: str = ""
    html: str | None = None
    headers: dict[str, str] = Field(
        default_factory=dict[str, str],
        description="Selected headers only, e.g. Auto-Submitted, In-Reply-To, List-Unsubscribe.",
    )


class OutgoingEmail(ContractModel):
    """One email to send through the connector (O3, O4, ADR-0006)."""

    member_id: MemberId
    to: EmailStr
    subject: str = Field(min_length=1, max_length=200)
    body_text: str = Field(min_length=1)
    body_html: str | None = Field(
        default=None,
        description="An HTML version of body_text, sent as its alternative (self-notices only).",
    )
    message_id: str = Field(description="Deterministic, see deterministic_message_id().")
    idempotency_key: IdempotencyKey
    opportunity_id: OpportunityId | None = None
    contact_id: Identifier | None = None
    in_reply_to: str | None = None
    attachments: list[str] = Field(
        default_factory=list[str], description="Paths in the member dir."
    )


class SendResult(ContractModel):
    """Outcome of :meth:`MailConnector.send` (O4, R1)."""

    status: SendStatus
    message_id: str
    detail: str = ""
    sent_at: AwareDatetime | None = None


def deterministic_message_id(key: IdempotencyKey, domain: str) -> str:
    """Return the RFC 5322 Message-ID for an email, derived only from its idempotency key,
    so a retried send carries the same ID and can be detected as a duplicate (ADR-0006)."""
    digest = hashlib.sha256(key.value.encode("utf-8")).hexdigest()[:32]
    return f"<{digest}@{domain.strip().lower()}>"


@runtime_checkable
class MailConnector(Protocol):
    """A member's mailbox (M1, M3, M4). Implemented by the mail module."""

    @property
    def name(self) -> str:
        """Connector name, e.g. ``"gmail_imap"``."""
        ...

    async def fetch_otp(self, request: OtpRequest) -> OtpResult:
        """Search only ``request.sender_domains`` after ``request.requested_at`` within the
        window, at most ``max_reads`` times; extract the code by rules (B4, BF4)."""
        ...

    async def fetch_job_mail(self, mail_filter: MailFilter) -> list[MailMessage]:
        """Fetch matching mail read-only with ``BODY.PEEK`` (E3, M4)."""
        ...

    async def send(self, message: OutgoingEmail) -> SendResult:
        """Send once; a Message-ID already in the sent log returns ``duplicate`` (R1).
        Policy (caps, allowlist, suppression) is checked by the caller first (S3, S6)."""
        ...

    async def health(self) -> ConnectorHealth:
        """Check the IMAP and SMTP login (ON7)."""
        ...


# --------------------------------------------------------------------------- inbox events (E3-E5)


class InboxChannel(StrEnum):
    """Where an inbox event came from (E3, E4)."""

    EMAIL = "email"
    LINKEDIN_DM = "linkedin_dm"
    LINKEDIN_NOTIFICATION = "linkedin_notification"


class MessageClass(StrEnum):
    """Classification of job mail, DMs and outreach replies (E3, E4, O6, QA3)."""

    OFFER = "offer"
    INTERVIEW = "interview"
    ASSESSMENT = "assessment"
    REJECTION = "rejection"
    ACKNOWLEDGEMENT = "acknowledgement"
    APPLICATION_VIEWED = "application_viewed"
    ACTION_NEEDED = "action_needed"
    RECRUITER_MESSAGE = "recruiter_message"
    POSITIVE_REPLY = "positive_reply"
    APPLY_VIA_CAREERS = "apply_via_careers"
    AUTO_REPLY = "auto_reply"
    BOUNCE = "bounce"
    OPT_OUT = "opt_out"
    OTP = "otp"
    JOB_ALERT = "job_alert"
    OTHER = "other"


class ActionItemKind(StrEnum):
    """Things the member must do, pulled from messages (E5)."""

    CODING_ASSESSMENT = "coding_assessment"
    TAKE_HOME = "take_home"
    SCHEDULE_INTERVIEW = "schedule_interview"
    CONFIRM_IDENTITY = "confirm_identity"
    COMPLETE_APPLICATION = "complete_application"
    OTHER = "other"


class ActionItem(ContractModel):
    """An action item with a deadline, e.g. a HackerRank link due Friday (E5)."""

    kind: ActionItemKind
    title: str
    url: str | None = None
    platform: str | None = Field(default=None, description="e.g. hackerrank, codility.")
    deadline: AwareDatetime | None = None
    opportunity_id: OpportunityId | None = None
    done: bool = False


class InboxEvent(ContractModel):
    """One classified email or LinkedIn message, deduplicated by ``external_id`` (E3, E4)."""

    id: Identifier | None = None
    member_id: MemberId
    channel: InboxChannel
    external_id: str = Field(min_length=1, description="Message-ID or LinkedIn thread ID.")
    thread_id: str | None = None
    sender: str
    subject: str = ""
    snippet: str = ""
    received_at: AwareDatetime
    classification: MessageClass | None = None
    confidence: float | None = Field(default=None, ge=0.0, le=1.0)
    opportunity_id: OpportunityId | None = None
    suggested_state: LifecycleState | None = None
    action_items: list[ActionItem] = Field(default_factory=list[ActionItem])


# --------------------------------------------------------------------------- notifications (E6)


class NotificationKind(StrEnum):
    """High-priority events worth an alert (E6, H7, TM3)."""

    OFFER = "offer"
    INTERVIEW = "interview"
    ASSESSMENT = "assessment"
    RECRUITER_DM = "recruiter_dm"
    ACTION_NEEDED = "action_needed"
    PARKED = "parked"
    PAUSED = "paused"
    KILL_SWITCH = "kill_switch"
    TOKEN_INVALID = "token_invalid"  # noqa: S105 - an enum label, not a secret
    DIGEST = "digest"
    OTHER = "other"


class Priority(StrEnum):
    """Alert priority; high goes out instantly, the rest may wait for the digest (E6)."""

    HIGH = "high"
    NORMAL = "normal"
    LOW = "low"


class Notification(ContractModel):
    """One alert to a member (E6). Never include secrets or OTPs (SEC1)."""

    member_id: MemberId
    kind: NotificationKind
    priority: Priority = Priority.NORMAL
    title: str = Field(min_length=1, max_length=200)
    body: str = Field(default="", max_length=4000)
    link: str | None = None
    opportunity_id: OpportunityId | None = None
    park_reason: ParkReason | None = None
    dedupe_key: str | None = Field(default=None, description="Same key -> sent once.")
    created_at: AwareDatetime = Field(default_factory=utc_now)


class NotifyResult(ContractModel):
    """Outcome of one notification on one channel."""

    channel: str
    delivered: bool
    detail: str = ""


@runtime_checkable
class Notifier(Protocol):
    """A notification channel: WhatsApp Cloud API, email digest, ... (E6, X3)."""

    @property
    def name(self) -> str:
        """Channel name, e.g. ``"whatsapp"``."""
        ...

    async def notify(self, notification: Notification) -> NotifyResult:
        """Deliver (or queue for the digest) one notification."""
        ...


# --------------------------------------------------------------------------- sheet (E7)


class SheetRow(ContractModel):
    """One monitoring-sheet row per opportunity (E7)."""

    opportunity_id: OpportunityId
    status: LifecycleState
    parked_reason: ParkReason | None = None
    company: str
    role: str
    location: str = ""
    source: str = ""
    resume_version: str = Field(default="", description="Artifact hash or fact-bank version (C10).")
    ats_score: float | None = Field(default=None, ge=0.0, le=100.0)
    discovered_at: AwareDatetime | None = None
    applied_at: AwareDatetime | None = None
    last_signal: str = ""
    last_signal_at: AwareDatetime | None = None
    next_action: str = ""
    url: str = ""


SHEET_COLUMNS: tuple[str, ...] = tuple(SheetRow.model_fields)
"""Column order for CSV/XLSX export and Google Sheets sync (E7)."""


class SyncResult(ContractModel):
    """Outcome of one sheet sync."""

    ok: bool
    rows_written: int = Field(default=0, ge=0)
    detail: str = ""


@runtime_checkable
class SheetSync(Protocol):
    """One-way sync of a member's sheet: engine -> destination (E7, ADR-0008)."""

    @property
    def name(self) -> str:
        """Destination name, e.g. ``"google_sheets"``."""
        ...

    async def sync(self, member_id: MemberId, rows: Sequence[SheetRow]) -> SyncResult:
        """Replace the destination's rows for ``member_id`` with ``rows``."""
        ...


@runtime_checkable
class InboxEventStore(Protocol):
    """Where inbox events are kept, deduplicated by ``(member_id, external_id)`` (E3,
    E4). Shared by the mail monitor and the LinkedIn inbox reader; the durable version
    belongs in the core store."""

    async def seen(self, member_id: MemberId, external_id: str) -> bool:
        """True when an event with ``external_id`` exists for ``member_id``."""
        ...

    async def add(self, event: InboxEvent) -> InboxEvent:
        """Store ``event`` (idempotent on ``external_id``) and return the stored one."""
        ...
