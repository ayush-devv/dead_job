"""Outreach records: contacts, email verification, messages and the suppression list
(O1-O7, S6, BF23, BF24, ADR-0006, ADR-0009).

These are module-local models. ADR-0009 names the matching core entities (**Contact**
with its verification status, **OutreachMessage** with a unique deterministic
Message-ID, and a **Suppression** list); the integrator promotes these shapes into the
shared contracts so ``snoozehire.store`` can persist them (see the module's
contract change requests).
"""

from __future__ import annotations

import hashlib
from datetime import datetime
from enum import StrEnum

from pydantic import AwareDatetime, EmailStr, Field, field_validator

from snoozehire.contracts._base import ContractModel, utc_now
from snoozehire.contracts.connectors import MessageClass
from snoozehire.contracts.jobs import normalize_company

__all__ = [
    "Contact",
    "ContactSource",
    "EmailVerification",
    "GenuinenessResult",
    "MessageStatus",
    "OutreachMessage",
    "Suppression",
    "SuppressionReason",
    "VerificationStatus",
    "company_key",
    "contact_id_for",
    "email_domain",
]


class VerificationStatus(StrEnum):
    """Result of verifying one address before any cold email (O1, BF24)."""

    VERIFIED = "verified"
    """The mailbox exists on a domain that is not catch-all (Reacher ``safe``)."""
    CATCH_ALL = "catch_all"
    """The domain accepts every address, so existence cannot be proven (O1: unverified)."""
    RISKY = "risky"
    """Reacher ``risky``: full inbox, disabled, role or disposable address..."""
    INVALID = "invalid"
    """The mailbox does not exist; a send would bounce."""
    UNKNOWN = "unknown"
    """The mail server did not answer, or the verifier failed; retry later."""
    NO_MAIL = "no_mail"
    """The domain has no MX record or does not accept mail."""
    UNCHECKED = "unchecked"
    """No verifier is configured; never treated as verified."""


class ContactSource(StrEnum):
    """Where a contact's address came from (O1)."""

    POST = "post"
    """Published in the hiring post itself."""
    PATTERN_GUESS = "pattern_guess"
    """Generated from the poster's name and the company domain, then verified."""
    MANUAL = "manual"
    """Entered by the member."""


class EmailVerification(ContractModel):
    """One verification of one address (BF24): reachability, catch-all, role, disposable, MX."""

    email: str
    status: VerificationStatus
    reachable: str = Field(default="", description="Raw verifier verdict, e.g. Reacher 'safe'.")
    catch_all: bool = False
    role_account: bool = False
    disposable: bool = False
    free_mail: bool = False
    has_mx: bool | None = None
    verifier: str = "reacher"
    detail: str = ""
    checked_at: AwareDatetime = Field(default_factory=utc_now)

    @property
    def verified(self) -> bool:
        """True only for a proven mailbox on a non-catch-all domain (O1)."""
        return self.status is VerificationStatus.VERIFIED


class GenuinenessResult(ContractModel):
    """The O2 genuineness check: the poster's current company matches the post's company
    **and** the email domain matches that company."""

    passed: bool
    company_match: bool
    domain_match: bool
    reasons: list[str] = Field(default_factory=list[str])


def email_domain(email: str) -> str:
    """Return the lower-cased domain part of ``email`` (empty when there is none)."""
    _, _, domain = email.strip().rpartition("@")
    return domain.lower()


def company_key(company: str) -> str:
    """The normalised company used for per-company budgets and caps (O7, A8)."""
    return normalize_company(company) or company.strip().lower()


def contact_id_for(member_id: str, email: str) -> str:
    """Deterministic contact ID from the member and the address.

    The same person found in two posts maps to one contact, so the per-campaign
    idempotency key stops a second first email to them (O7, R1).
    """
    digest = hashlib.sha256(f"{member_id}\x1f{email.strip().lower()}".encode()).hexdigest()
    return f"c-{digest[:24]}"


class Contact(ContractModel):
    """A person the member may email: one per address per member (O1, O2, O7, M4).

    ``opportunity_ids`` is the allowlist: ``send_email`` only sends to a contact for an
    opportunity listed here (S3, ADR-0006).
    """

    id: str = Field(pattern=r"^c-[0-9a-f]{24}$")
    member_id: str
    email: EmailStr
    name: str = ""
    company: str = Field(min_length=1)
    company_key: str = Field(min_length=1)
    domain: str = Field(min_length=1)
    source: ContactSource
    pattern: str | None = Field(default=None, description="The address pattern that matched.")
    verification: EmailVerification | None = None
    genuineness: GenuinenessResult | None = None
    opportunity_ids: list[str] = Field(default_factory=list[str])
    member_approved: bool = Field(
        default=False,
        description="The member approved this address even though it is unverified "
        "(catch-all, risky, unknown) or failed the genuineness check.",
    )
    created_at: AwareDatetime = Field(default_factory=utc_now)
    updated_at: AwareDatetime = Field(default_factory=utc_now)

    @field_validator("email")
    @classmethod
    def _lower(cls, value: str) -> str:
        return value.strip().lower()

    @classmethod
    def create(
        cls,
        *,
        member_id: str,
        email: str,
        company: str,
        source: ContactSource,
        name: str = "",
        pattern: str | None = None,
        opportunity_id: str | None = None,
    ) -> Contact:
        """Build a contact with its deterministic ID, domain and company key."""
        address = email.strip().lower()
        return cls(
            id=contact_id_for(member_id, address),
            member_id=member_id,
            email=address,
            name=name.strip(),
            company=company.strip(),
            company_key=company_key(company),
            domain=email_domain(address),
            source=source,
            pattern=pattern,
            opportunity_ids=[opportunity_id] if opportunity_id else [],
        )

    @property
    def verified(self) -> bool:
        """True when the latest verification proved the mailbox (O1, BF24)."""
        return self.verification is not None and self.verification.verified

    @property
    def genuine(self) -> bool:
        """True when the O2 genuineness check passed."""
        return self.genuineness is not None and self.genuineness.passed

    @property
    def first_name(self) -> str:
        """The first word of the name, for the greeting ("" when unknown)."""
        parts = self.name.split()
        return parts[0] if parts else ""

    def allowlisted_for(self, opportunity_id: str) -> bool:
        """True when this contact may be emailed about ``opportunity_id`` (S3)."""
        return opportunity_id in self.opportunity_ids


class MessageStatus(StrEnum):
    """State of one outreach email in the sent log (O4, R1)."""

    DRAFT = "draft"
    SENDING = "sending"
    SENT = "sent"
    FAILED = "failed"
    UNCERTAIN = "uncertain"
    DRY_RUN = "dry_run"
    BOUNCED = "bounced"


class OutreachMessage(ContractModel):
    """One email of a campaign to one contact: sequence 0 is the first mail, 1 the
    follow-up (O4, O5, O7). ``idempotency_key`` and ``message_id`` are unique."""

    member_id: str
    contact_id: str
    opportunity_id: str | None = None
    campaign: str = Field(min_length=1)
    sequence: int = Field(ge=0, le=1)
    idempotency_key: str = Field(min_length=1)
    message_id: str = Field(min_length=3)
    to: EmailStr
    subject: str = Field(min_length=1, max_length=200)
    body_text: str = Field(min_length=1)
    attachments: list[str] = Field(default_factory=list[str])
    in_reply_to: str | None = None
    status: MessageStatus = MessageStatus.DRAFT
    attempts: int = Field(default=0, ge=0)
    detail: str = ""
    created_at: AwareDatetime = Field(default_factory=utc_now)
    sent_at: AwareDatetime | None = None
    follow_up_due_at: AwareDatetime | None = None
    reply_class: MessageClass | None = None
    reply_message_id: str | None = None
    replied_at: AwareDatetime | None = None

    @property
    def replied(self) -> bool:
        """True once any reply (other than an auto-reply) was matched to this message."""
        return self.reply_class is not None and self.reply_class is not MessageClass.AUTO_REPLY

    def follow_up_due(self, now: datetime) -> bool:
        """True when this first email needs its one follow-up now (O5)."""
        return (
            self.sequence == 0
            and self.status is MessageStatus.SENT
            and not self.replied
            and self.follow_up_due_at is not None
            and now >= self.follow_up_due_at
        )


class SuppressionReason(StrEnum):
    """Why an address may never be emailed again (O6, S6)."""

    OPT_OUT = "opt_out"
    BOUNCE = "bounce"
    MANUAL = "manual"


class Suppression(ContractModel):
    """A permanent suppression entry (O6). ``address`` is a full address, or
    ``@domain`` to suppress a whole domain."""

    member_id: str
    address: str = Field(min_length=2, max_length=320)
    reason: SuppressionReason
    detail: str = ""
    source_message_id: str | None = None
    created_at: AwareDatetime = Field(default_factory=utc_now)

    @field_validator("address")
    @classmethod
    def _normalise(cls, value: str) -> str:
        return value.strip().lower()

    def matches(self, email: str) -> bool:
        """True when this entry suppresses ``email``."""
        address = email.strip().lower()
        if self.address.startswith("@"):
            return address.endswith(self.address)
        return address == self.address
