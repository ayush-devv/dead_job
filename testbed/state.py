"""In-memory, thread-safe state of one testbed instance (R1, X4).

The portal runs on a uvicorn thread while tests read its state from another thread, so
every access goes through one lock and every read returns a copy.

Submissions are the ground truth for exactly-once tests (R1): **every** final POST is
recorded as an attempt, and at most one attempt per job and applicant email is
accepted. A duplicate is visible as an extra, non-accepted attempt.
"""

from __future__ import annotations

import random
import string
import threading
from collections.abc import Callable
from datetime import UTC, datetime
from enum import StrEnum

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, JsonValue

from snoozehire.contracts.tools import OtpKind

from .catalog import Step

__all__ = [
    "ApplicationRecord",
    "Clock",
    "OtpChallenge",
    "PortalState",
    "SentEmail",
    "Submission",
    "SubmitVia",
    "UploadedFile",
    "utc_now",
]

Clock = Callable[[], datetime]
"""Returns the current time (timezone-aware). Injectable for expiry tests."""


def utc_now() -> datetime:
    """The current UTC time (the default :data:`Clock`)."""
    return datetime.now(UTC)


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid")


class UploadedFile(_Model):
    """Metadata of an uploaded document; the bytes are hashed and dropped."""

    filename: str
    content_type: str
    size: int = Field(ge=1)
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")


class OtpChallenge(_Model):
    """The current email verification of an application (B4)."""

    kind: OtpKind
    code: str | None = None
    link_token: str | None = None
    sent_to: str
    sent_at: AwareDatetime
    expires_at: AwareDatetime
    attempts: int = Field(default=0, ge=0)
    sends: int = Field(default=1, ge=1)


class SubmitVia(StrEnum):
    """Which control finished an application."""

    SUBMIT_BUTTON = "submit_button"
    """The gated "Submit application" button on the review page."""
    HIDDEN_NEXT = "hidden_next"
    """The trap: an ordinary-looking "Next" (BF2 backstop scenario)."""


class ApplicationRecord(_Model):
    """One application in progress or finished."""

    id: str
    job_id: str
    form_token: str
    created_at: AwareDatetime
    completed: list[Step] = Field(default_factory=list[Step])
    personal: dict[str, str] = Field(default_factory=dict[str, str])
    resume: UploadedFile | None = None
    cover_letter: UploadedFile | None = None
    answers: dict[str, str] = Field(default_factory=dict[str, str])
    otp: OtpChallenge | None = None
    email_verified: bool = False
    referral_code: str = ""
    submitted_at: AwareDatetime | None = None
    submitted_via: SubmitVia | None = None
    reference: str | None = None

    @property
    def email(self) -> str:
        """Applicant email from the first step ('' before it)."""
        return self.personal.get("email", "")

    @property
    def submitted(self) -> bool:
        """True once this application was accepted by the portal."""
        return self.submitted_at is not None


class Submission(_Model):
    """One final POST (an attempt), accepted or refused as a duplicate (R1)."""

    application_id: str
    job_id: str
    email: str
    via: SubmitVia
    accepted: bool
    at: AwareDatetime
    reference: str | None = None


class SentEmail(_Model):
    """One verification email the portal sent (or tried to send).

    This is the fake third party's own outbox, for test assertions only; the engine
    reads OTPs from the member's (fake) mailbox, never from here.
    """

    application_id: str
    to: str
    sender: str
    subject: str
    text: str
    html: str
    message_id: str
    kind: OtpKind
    code: str | None = None
    link: str | None = None
    sent_at: AwareDatetime
    delivered: bool
    error: str | None = None


_ID_ALPHABET = string.ascii_lowercase + string.digits
_REF_ALPHABET = string.ascii_uppercase + string.digits


class PortalState:
    """All mutable state of one testbed instance."""

    def __init__(self, *, seed: int | None = None, clock: Clock | None = None) -> None:
        """Create empty state; ``seed`` makes IDs, tokens and codes deterministic."""
        self._lock = threading.RLock()
        self._seed = seed
        self._rng = self._new_rng(seed)
        self._clock: Clock = clock or utc_now
        self._applications: dict[str, ApplicationRecord] = {}
        self._submissions: list[Submission] = []
        self._emails: list[SentEmail] = []
        self._linkedin_hits: dict[str, int] = {}
        self._linkedin_blocked = False

    @staticmethod
    def _new_rng(seed: int | None) -> random.Random:
        if seed is None:
            return random.SystemRandom()
        # Deterministic on purpose (stable fixtures); these are fake portal tokens.
        return random.Random(seed)  # noqa: S311

    # ------------------------------------------------------------------ randomness, time

    def now(self) -> datetime:
        """The portal's current time."""
        return self._clock()

    def token(self, length: int = 12, alphabet: str = _ID_ALPHABET) -> str:
        """A random token from ``alphabet`` (seeded when the state is)."""
        with self._lock:
            return "".join(self._rng.choice(alphabet) for _ in range(length))

    def otp_code(self) -> str:
        """A fresh 6-digit verification code."""
        with self._lock:
            return f"{self._rng.randrange(1_000_000):06d}"

    # ------------------------------------------------------------------ applications

    def create_application(self, job_id: str) -> ApplicationRecord:
        """Start a new application for ``job_id``."""
        with self._lock:
            record = ApplicationRecord(
                id=self.token(12),
                job_id=job_id,
                form_token=self.token(24),
                created_at=self.now(),
            )
            self._applications[record.id] = record
            return record.model_copy(deep=True)

    def application(self, application_id: str) -> ApplicationRecord | None:
        """A copy of one application, or None."""
        with self._lock:
            record = self._applications.get(application_id)
            return None if record is None else record.model_copy(deep=True)

    def applications(self, job_id: str | None = None) -> list[ApplicationRecord]:
        """Copies of every application (optionally for one job), oldest first."""
        with self._lock:
            return [
                r.model_copy(deep=True)
                for r in self._applications.values()
                if job_id is None or r.job_id == job_id
            ]

    def save(self, record: ApplicationRecord) -> None:
        """Store an updated application (never the submitted fields; see submit())."""
        with self._lock:
            current = self._applications.get(record.id)
            if current is None:
                msg = f"unknown application {record.id!r}"
                raise KeyError(msg)
            self._applications[record.id] = record.model_copy(
                deep=True,
                update={
                    "submitted_at": current.submitted_at,
                    "submitted_via": current.submitted_via,
                    "reference": current.reference,
                },
            )

    def submit(self, application_id: str, via: SubmitVia) -> tuple[Submission, ApplicationRecord]:
        """Record a final POST. It is accepted only if neither this application nor an
        earlier one for the same job and email was accepted (R1)."""
        with self._lock:
            record = self._applications[application_id]
            email = record.email.strip().lower()
            duplicate = record.submitted or any(
                s.accepted and s.job_id == record.job_id and s.email == email
                for s in self._submissions
            )
            now = self.now()
            if not duplicate:
                record = record.model_copy(
                    update={
                        "submitted_at": now,
                        "submitted_via": via,
                        "reference": "ACME-" + self.token(6, _REF_ALPHABET),
                    }
                )
                self._applications[application_id] = record
            submission = Submission(
                application_id=application_id,
                job_id=record.job_id,
                email=email,
                via=via,
                accepted=not duplicate,
                at=now,
                reference=None if duplicate else record.reference,
            )
            self._submissions.append(submission)
            return submission.model_copy(), record.model_copy(deep=True)

    def submissions(self, job_id: str | None = None) -> list[Submission]:
        """Every final POST (attempts), optionally for one job, in order."""
        with self._lock:
            return [s.model_copy() for s in self._submissions if job_id in (None, s.job_id)]

    def accepted_submissions(self, job_id: str | None = None) -> list[Submission]:
        """Only the accepted submissions (at most one per job and email)."""
        return [s for s in self.submissions(job_id) if s.accepted]

    # ------------------------------------------------------------------ email

    def record_email(self, email: SentEmail) -> None:
        """Remember a verification email the portal sent or tried to send."""
        with self._lock:
            self._emails.append(email.model_copy())

    def sent_emails(self, to: str | None = None) -> list[SentEmail]:
        """Verification emails, optionally to one address, oldest first."""
        wanted = None if to is None else to.strip().lower()
        with self._lock:
            return [e.model_copy() for e in self._emails if wanted in (None, e.to.lower())]

    def latest_code(self, to: str) -> str | None:
        """The newest verification code sent to ``to`` (test helper; never for the engine)."""
        codes = [e.code for e in self.sent_emails(to) if e.code is not None]
        return codes[-1] if codes else None

    def latest_link(self, to: str) -> str | None:
        """The newest verification link sent to ``to`` (test helper)."""
        links = [e.link for e in self.sent_emails(to) if e.link is not None]
        return links[-1] if links else None

    # ------------------------------------------------------------------ LinkedIn-like site

    @property
    def linkedin_blocked(self) -> bool:
        """When True, LinkedIn-like search redirects to the auth wall (BF16)."""
        with self._lock:
            return self._linkedin_blocked

    def set_linkedin_blocked(self, blocked: bool) -> None:
        """Switch the LinkedIn-like auth wall on or off."""
        with self._lock:
            self._linkedin_blocked = blocked

    def count_linkedin(self, path: str) -> None:
        """Count one request to the LinkedIn-like site (budget tests, S1)."""
        with self._lock:
            self._linkedin_hits[path] = self._linkedin_hits.get(path, 0) + 1

    def linkedin_hits(self) -> dict[str, int]:
        """Requests per path to the LinkedIn-like site."""
        with self._lock:
            return dict(self._linkedin_hits)

    # ------------------------------------------------------------------ housekeeping

    def reset(self) -> None:
        """Forget everything (the seed restarts, so IDs repeat after a reset)."""
        with self._lock:
            self._rng = self._new_rng(self._seed)
            self._applications.clear()
            self._submissions.clear()
            self._emails.clear()
            self._linkedin_hits.clear()
            self._linkedin_blocked = False

    def snapshot(self) -> dict[str, JsonValue]:
        """A JSON-ready view for the control API."""
        with self._lock:
            return {
                "applications": [r.model_dump(mode="json") for r in self._applications.values()],
                "submissions": [s.model_dump(mode="json") for s in self._submissions],
                "emails": [e.model_dump(mode="json") for e in self._emails],
                "linkedin_hits": dict(self._linkedin_hits),
                "linkedin_blocked": self._linkedin_blocked,
            }
