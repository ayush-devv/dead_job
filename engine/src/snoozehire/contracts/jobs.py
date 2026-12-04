"""Jobs, opportunities and their lifecycle (E1, E2, X1, X8, A4, BF1, BF17, BF20, LOC1-LOC7).

A :class:`JobPosting` is one normalised listing from one or more sources. An
:class:`Opportunity` is the single per-member record that every module reads and writes
(E1): it carries the lifecycle state (E2), the parked flag, the screening decision and
the cross-source :class:`IdentityKey` (X8).

Persistence goes through the :class:`OpportunityStore` protocol, implemented by the
``core`` module (``snoozehire.store``). Every other module codes against this protocol
and can test against an in-memory fake.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Collection
from enum import StrEnum
from typing import Protocol, Self, runtime_checkable

from pydantic import AwareDatetime, Field, NonNegativeFloat, field_validator, model_validator

from ._base import (
    ContractModel,
    FrozenContractModel,
    Identifier,
    MemberId,
    OpportunityId,
    utc_now,
)

__all__ = [
    "IDENTITY_VERSION",
    "LIFECYCLE_TRANSITIONS",
    "POST_SUBMIT_STATES",
    "SCREENED_STATES",
    "SUBMITTED_STATES",
    "TERMINAL_STATES",
    "ApplyRoute",
    "ApplyRouteKind",
    "IdentityKey",
    "JobPosting",
    "LifecycleEvent",
    "LifecycleState",
    "Location",
    "Observation",
    "ObservationKind",
    "Opportunity",
    "OpportunityStore",
    "ParkInfo",
    "ParkReason",
    "PortalKind",
    "Salary",
    "SalaryInterval",
    "SalarySource",
    "ScreenCode",
    "ScreeningDecision",
    "ScreeningReason",
    "SourceKind",
    "SourceRef",
    "UpsertResult",
    "WorkMode",
    "can_transition",
    "normalize_company",
    "normalize_title",
]


# --------------------------------------------------------------------------- enums


class SourceKind(StrEnum):
    """Where a posting was found (X1, A1, D1, BF16, BF21, BF22, ON10)."""

    LINKEDIN_SEARCH = "linkedin_search"
    NAUKRI_SEARCH = "naukri_search"
    """Naukri's own result pages, read in the member's signed-in browser (S1)."""
    LINKEDIN_POST = "linkedin_post"
    JOBSPY = "jobspy"
    JOB_ALERT_EMAIL = "job_alert_email"
    ATS_BOARD_API = "ats_board_api"
    COMPANY_PAGE = "company_page"
    MANUAL_URL = "manual_url"
    PRIOR_HISTORY = "prior_history"
    TESTBED = "testbed"


class PortalKind(StrEnum):
    """The application portal behind an apply route (B1, X2)."""

    LINKEDIN = "linkedin"
    WORKDAY = "workday"
    GREENHOUSE = "greenhouse"
    LEVER = "lever"
    ASHBY = "ashby"
    ICIMS = "icims"
    SMARTRECRUITERS = "smartrecruiters"
    TALEO = "taleo"
    WORKABLE = "workable"
    NAUKRI = "naukri"
    TESTBED = "testbed"
    UNKNOWN = "unknown"


class ApplyRouteKind(StrEnum):
    """How an opportunity is applied to (A5, B1, D3)."""

    LINKEDIN_EASY_APPLY = "linkedin_easy_apply"
    EXTERNAL_PORTAL = "external_portal"
    EMAIL = "email"
    LINKEDIN_DM = "linkedin_dm"
    COMMENT = "comment"
    UNKNOWN = "unknown"


class WorkMode(StrEnum):
    """Work arrangement stated by the posting (C1, LOC4)."""

    ONSITE = "onsite"
    HYBRID = "hybrid"
    REMOTE = "remote"
    UNKNOWN = "unknown"


class SalaryInterval(StrEnum):
    """Pay interval of a salary figure (BF17)."""

    HOUR = "hour"
    DAY = "day"
    WEEK = "week"
    MONTH = "month"
    YEAR = "year"


class SalarySource(StrEnum):
    """Where a salary figure came from (BF17)."""

    DIRECT = "direct"
    DESCRIPTION = "description"
    ESTIMATED = "estimated"


_ANNUAL_MULTIPLIER: dict[SalaryInterval, float] = {
    SalaryInterval.HOUR: 2080.0,
    SalaryInterval.DAY: 260.0,
    SalaryInterval.WEEK: 52.0,
    SalaryInterval.MONTH: 12.0,
    SalaryInterval.YEAR: 1.0,
}


class LifecycleState(StrEnum):
    """Opportunity lifecycle (E2).

    ``discovered -> screened (eligible / skipped / closed) -> prepared -> submitted``
    (confirmed, BF2) or ``unknown`` (submit not confirmed; re-check before any retry)
    ``-> acknowledged -> viewed -> assessment -> interview -> offer / rejected /
    ghosted / withdrawn``. ``submitted_unplanned`` is the BF2 backstop outcome
    (ADR-0005): a control that was not the gated Submit turned out to submit.
    Parking is orthogonal to the state; see :class:`ParkInfo`.
    """

    DISCOVERED = "discovered"
    SCREENED_ELIGIBLE = "screened_eligible"
    SCREENED_SKIPPED = "screened_skipped"
    SCREENED_CLOSED = "screened_closed"
    PREPARED = "prepared"
    SUBMITTED = "submitted"
    SUBMITTED_UNPLANNED = "submitted_unplanned"
    UNKNOWN = "unknown"
    ACKNOWLEDGED = "acknowledged"
    VIEWED = "viewed"
    ASSESSMENT = "assessment"
    INTERVIEW = "interview"
    OFFER = "offer"
    REJECTED = "rejected"
    GHOSTED = "ghosted"
    WITHDRAWN = "withdrawn"


_S = LifecycleState

SCREENED_STATES: frozenset[LifecycleState] = frozenset(
    {_S.SCREENED_ELIGIBLE, _S.SCREENED_SKIPPED, _S.SCREENED_CLOSED}
)
"""The three outcomes of screening (A4, BF1)."""

SUBMITTED_STATES: frozenset[LifecycleState] = frozenset({_S.SUBMITTED, _S.SUBMITTED_UNPLANNED})
"""States that prove an application went out; the idempotency key is consumed (R1)."""

_PROGRESS: frozenset[LifecycleState] = frozenset(
    {_S.ACKNOWLEDGED, _S.VIEWED, _S.ASSESSMENT, _S.INTERVIEW}
)
_OUTCOMES: frozenset[LifecycleState] = frozenset({_S.OFFER, _S.REJECTED, _S.GHOSTED, _S.WITHDRAWN})

POST_SUBMIT_STATES: frozenset[LifecycleState] = SUBMITTED_STATES | _PROGRESS | _OUTCOMES
"""Every state reachable only after an application went out (E2, E3)."""

TERMINAL_STATES: frozenset[LifecycleState] = frozenset({_S.REJECTED, _S.WITHDRAWN})
"""States with no outgoing transition."""


def _after_submit(current: LifecycleState) -> frozenset[LifecycleState]:
    # Mail and inbox signals arrive in any order, so progress states reach each other.
    return (_PROGRESS | _OUTCOMES) - {current}


LIFECYCLE_TRANSITIONS: dict[LifecycleState, frozenset[LifecycleState]] = {
    _S.DISCOVERED: frozenset({*SCREENED_STATES, _S.WITHDRAWN}),
    _S.SCREENED_ELIGIBLE: frozenset(
        {_S.PREPARED, _S.SCREENED_SKIPPED, _S.SCREENED_CLOSED, _S.WITHDRAWN}
    ),
    # Re-screening after a config change (G2) or a posting re-check (BF1).
    _S.SCREENED_SKIPPED: frozenset({_S.SCREENED_ELIGIBLE, _S.SCREENED_CLOSED}),
    _S.SCREENED_CLOSED: frozenset({_S.SCREENED_ELIGIBLE}),
    # A7 re-check right before Submit can still skip or close it.
    _S.PREPARED: frozenset(
        {
            *SUBMITTED_STATES,
            _S.UNKNOWN,
            _S.SCREENED_SKIPPED,
            _S.SCREENED_CLOSED,
            _S.WITHDRAWN,
        }
    ),
    # BF2: an unconfirmed submit is re-checked; it is resolved one way or the other.
    _S.UNKNOWN: frozenset(
        {*SUBMITTED_STATES, _S.PREPARED, _S.SCREENED_CLOSED, *_PROGRESS, *_OUTCOMES}
    ),
    _S.SUBMITTED: _after_submit(_S.SUBMITTED),
    _S.SUBMITTED_UNPLANNED: _after_submit(_S.SUBMITTED_UNPLANNED),
    _S.ACKNOWLEDGED: _after_submit(_S.ACKNOWLEDGED),
    _S.VIEWED: _after_submit(_S.VIEWED),
    _S.ASSESSMENT: _after_submit(_S.ASSESSMENT),
    _S.INTERVIEW: _after_submit(_S.INTERVIEW),
    _S.GHOSTED: _after_submit(_S.GHOSTED),
    _S.OFFER: frozenset({_S.WITHDRAWN, _S.REJECTED}),
    _S.REJECTED: frozenset(),
    _S.WITHDRAWN: frozenset(),
}
"""Allowed lifecycle transitions (E2, R3). Stores must refuse anything else."""


def can_transition(current: LifecycleState, target: LifecycleState) -> bool:
    """Return True when ``current -> target`` is an allowed lifecycle move (E2, R3)."""
    return target in LIFECYCLE_TRANSITIONS[current]


class ParkReason(StrEnum):
    """Why a job is parked for the member (E2 "parked (reason)", B6, BF5, BF7, BF11, H9)."""

    CAPTCHA = "captcha"
    BOT_WALL = "bot_wall"
    TWO_FACTOR = "two_factor"
    SIGN_IN_REQUIRED = "sign_in_required"
    NEEDS_ANSWER = "needs_answer"
    LOW_CONFIDENCE = "low_confidence"
    SENSITIVE_FIELD = "sensitive_field"
    ID_UPLOAD_APPROVAL = "id_upload_approval"
    LOCATION_UNKNOWN = "location_unknown"
    UPLOAD_BLOCKED = "upload_blocked"
    NEEDS_CODE = "needs_code"
    BUDGET_EXCEEDED = "budget_exceeded"
    DM_OR_COMMENT = "dm_or_comment"
    ACCOUNT_WARNING = "account_warning"
    SELECTOR_BROKEN = "selector_broken"
    STUCK = "stuck"
    SCAM_SUSPECTED = "scam_suspected"
    UNKNOWN_PORTAL = "unknown_portal"
    UNCONFIRMED_SUBMIT = "unconfirmed_submit"
    ADAPTER_FAILED = "adapter_failed"
    TOKEN_INVALID = "token_invalid"  # noqa: S105 - an enum label, not a secret
    UNVERIFIED_CONTACT = "unverified_contact"
    """Outreach: the recipient's address could not be verified (O1, BF24)."""
    CONTACT_NOT_FOUND = "contact_not_found"
    """Outreach: no address for the poster was found (O1)."""
    SITE_NOT_ALLOWED = "site_not_allowed"
    """The apply flow went to a site outside the job's pinned hosts (engine-observed,
    ``ParkInfo.host``); the member may allow it for that employer once (ADR-0005)."""
    OTHER = "other"


class ScreenCode(StrEnum):
    """Machine-readable screening rule outcome (A4, A8, LOC1-LOC7, BF13-BF17, PR-6)."""

    OK = "ok"
    ROLE_FAMILY = "role_family"
    LEVEL = "level"
    YEARS = "years"
    STACK_MATCH = "stack_match"
    WORK_AUTHORIZATION = "work_authorization"
    LOCATION = "location"
    LOCATION_UNKNOWN = "location_unknown"
    REMOTE = "remote"
    LANGUAGE = "language"
    SALARY = "salary"
    BLOCKLIST = "blocklist"
    BAD_WORDS = "bad_words"
    CLEARANCE = "clearance"
    TITLE_EXCLUDE = "title_exclude"
    COOLDOWN = "cooldown"
    COMPANY_CAP = "company_cap"
    ALREADY_APPLIED = "already_applied"
    CLOSED = "closed"
    SCAM = "scam"


class ObservationKind(StrEnum):
    """Ghost and repost signals, reported as observations, not verdicts (BF20)."""

    GHOST_SUSPECTED = "ghost_suspected"
    REPOST = "repost"
    DUPLICATE_REQUISITION = "duplicate_requisition"
    STALE_POSTING = "stale_posting"
    AGGREGATOR = "aggregator"


# --------------------------------------------------------------------------- value models


class Location(ContractModel):
    """One location of a posting, after alias normalisation (LOC2, LOC3)."""

    raw: str = Field(description="Location text exactly as the source gave it.")
    city: str | None = Field(default=None, description="Canonical city name (LOC2).")
    region: str | None = Field(default=None, description="State, province or region label.")
    country: str | None = Field(default=None, description="ISO 3166-1 alpha-2 code, upper case.")
    remote: bool = False

    @field_validator("country")
    @classmethod
    def _country_code(cls, value: str | None) -> str | None:
        if value is None:
            return None
        code = value.strip().upper()
        if not re.fullmatch(r"[A-Z]{2}", code):
            msg = f"country must be an ISO 3166-1 alpha-2 code, got {value!r}"
            raise ValueError(msg)
        return code


class Salary(ContractModel):
    """A parsed salary figure (BF17). Amounts are in ``currency`` per ``interval``."""

    min_amount: NonNegativeFloat | None = None
    max_amount: NonNegativeFloat | None = None
    currency: str = Field(pattern=r"^[A-Z]{3}$", description="ISO 4217 code.")
    interval: SalaryInterval = SalaryInterval.YEAR
    source: SalarySource = SalarySource.DIRECT

    @model_validator(mode="after")
    def _range(self) -> Self:
        if self.min_amount is None and self.max_amount is None:
            msg = "salary needs at least one of min_amount or max_amount"
            raise ValueError(msg)
        if (
            self.min_amount is not None
            and self.max_amount is not None
            and self.min_amount > self.max_amount
        ):
            msg = "salary min_amount must not exceed max_amount"
            raise ValueError(msg)
        return self

    def annualized(self) -> tuple[float | None, float | None]:
        """Return ``(min, max)`` per year in the same currency (BF17, BF12)."""
        factor = _ANNUAL_MULTIPLIER[self.interval]
        low = None if self.min_amount is None else self.min_amount * factor
        high = None if self.max_amount is None else self.max_amount * factor
        return low, high


class SourceRef(ContractModel):
    """One sighting of a posting in one source (X1, X8, D4)."""

    source: SourceKind
    source_job_id: str | None = Field(default=None, max_length=256)
    url: str | None = Field(default=None, max_length=4096)
    seen_at: AwareDatetime = Field(default_factory=utc_now)

    @property
    def source_key(self) -> str | None:
        """``"<source>:<id>"`` used by :class:`IdentityKey`, or None without an ID."""
        if not self.source_job_id:
            return None
        return f"{self.source.value}:{self.source_job_id.strip().lower()}"


class ApplyRoute(ContractModel):
    """How to apply: Easy Apply, an external portal, email or a DM (A5, B1, D3)."""

    kind: ApplyRouteKind
    url: str | None = Field(default=None, max_length=4096)
    portal: PortalKind = PortalKind.UNKNOWN


class JobPosting(ContractModel):
    """A normalised job record from any source (X1).

    ``description`` and ``company_about`` are untrusted text (S3): they may be shown to
    tool-less model runs but must never be treated as instructions.
    """

    id: Identifier | None = None
    title: str = Field(min_length=1, max_length=512)
    company: str = Field(min_length=1, max_length=512)
    locations: list[Location] = Field(default_factory=list[Location])
    work_mode: WorkMode = WorkMode.UNKNOWN
    description: str = ""
    description_language: str | None = Field(
        default=None, description="ISO 639-1 code of the JD language (LOC7)."
    )
    company_about: str | None = None
    apply_route: ApplyRoute = Field(default_factory=lambda: ApplyRoute(kind=ApplyRouteKind.UNKNOWN))
    source_refs: list[SourceRef] = Field(min_length=1)
    requisition_id: str | None = Field(default=None, max_length=256)
    posted_at: AwareDatetime | None = None
    salary: Salary | None = None
    seniority: str | None = None
    employment_type: str | None = None
    extras: dict[str, str] = Field(default_factory=dict[str, str])

    def identity(self) -> IdentityKey:
        """Return the cross-source identity key of this posting (X8)."""
        return IdentityKey.from_posting(self)


# --------------------------------------------------------------------------- identity (X8)

IDENTITY_VERSION = 1
"""Bump when :func:`normalize_company` or :func:`normalize_title` change behaviour."""

_COMPANY_SUFFIXES = (
    "private limited",
    "pvt ltd",
    "pvt",
    "limited",
    "ltd",
    "incorporated",
    "inc",
    "llc",
    "llp",
    "plc",
    "corporation",
    "corp",
    "co",
    "gmbh",
    "ag",
    "sa",
    "bv",
    "pte",
    "pty",
)

_TITLE_ABBREVIATIONS: dict[str, str] = {
    "sr": "senior",
    "snr": "senior",
    "jr": "junior",
    "jnr": "junior",
    "sde": "software development engineer",
    "swe": "software engineer",
    "eng": "engineer",
    "engg": "engineer",
    "dev": "developer",
    "mgr": "manager",
    "fullstack": "full stack",
    "backend": "back end",
    "frontend": "front end",
    "ml": "machine learning",
}

_ROMAN = {"i": "1", "ii": "2", "iii": "3", "iv": "4", "v": "5"}


def _fold(text: str) -> str:
    folded = unicodedata.normalize("NFKD", text)
    folded = "".join(ch for ch in folded if not unicodedata.combining(ch))
    folded = folded.lower().replace("&", " and ")
    return re.sub(r"[^a-z0-9]+", " ", folded).strip()


def normalize_company(name: str) -> str:
    """Normalise a company name for identity matching (X8).

    Lower-cases, strips accents and punctuation, and drops trailing legal suffixes
    ("Acme Pvt. Ltd." -> "acme").
    """
    words = _fold(name).split()
    changed = True
    while changed and len(words) > 1:
        changed = False
        for suffix in _COMPANY_SUFFIXES:
            parts = suffix.split()
            if len(words) > len(parts) and words[-len(parts) :] == parts:
                words = words[: -len(parts)]
                changed = True
                break
    return " ".join(words)


def normalize_title(title: str) -> str:
    """Normalise a job title for identity matching (X8).

    Expands common abbreviations ("Sr. SDE II" -> "senior software development
    engineer 2"), maps roman level numerals to digits and collapses whitespace.
    """
    out: list[str] = []
    for word in _fold(title).split():
        if word in _ROMAN:
            out.append(_ROMAN[word])
        else:
            out.extend(_TITLE_ABBREVIATIONS.get(word, word).split())
    return " ".join(out)


class IdentityKey(FrozenContractModel, frozen=True):
    """Cross-source identity of one job (X8, R1).

    Two keys describe the same job when the normalised company matches and either a
    source job ID is shared, or the requisition IDs are equal, or (when at most one
    side has a requisition ID) the normalised titles are equal.
    """

    version: int = IDENTITY_VERSION
    company: str = Field(min_length=1)
    title: str = Field(min_length=1)
    requisition_id: str | None = None
    source_ids: frozenset[str] = frozenset()

    @property
    def primary(self) -> str:
        """A stable string for indexing: ``company|title|requisition``."""
        return f"{self.company}|{self.title}|{self.requisition_id or ''}"

    def matches(self, other: IdentityKey) -> bool:
        """Return True when both keys describe the same job (X8)."""
        if self.company != other.company:
            return False
        if self.source_ids & other.source_ids:
            return True
        if self.requisition_id and other.requisition_id:
            return self.requisition_id == other.requisition_id
        return self.title == other.title

    @classmethod
    def from_posting(cls, posting: JobPosting) -> IdentityKey:
        """Build the identity key for ``posting`` (X8)."""
        source_ids = frozenset(
            key for key in (ref.source_key for ref in posting.source_refs) if key is not None
        )
        requisition = posting.requisition_id.strip().lower() if posting.requisition_id else None
        return cls(
            company=normalize_company(posting.company) or posting.company.strip().lower(),
            title=normalize_title(posting.title) or posting.title.strip().lower(),
            requisition_id=requisition or None,
            source_ids=source_ids,
        )


# --------------------------------------------------------------------------- park, screen


class ParkInfo(ContractModel):
    """Why and where a job is parked, and what the member must do (E2, H9, B6)."""

    reason: ParkReason
    detail: str = ""
    action: str | None = Field(
        default=None, description="What the member should do, e.g. 'sign in again'."
    )
    step: str | None = Field(
        default=None, description="Workflow step to resume from after resolution (H9)."
    )
    host: str | None = Field(
        default=None,
        max_length=253,
        description=(
            "For ``site_not_allowed``: the host the gated browser refused (recorded by the "
            "browser itself, never taken from a model's words, S3)."
        ),
    )
    engine_version: str | None = Field(
        default=None,
        max_length=128,
        description=(
            "The engine version the job parked under (``snoozehire.engine_version``); "
            "an engine-fault park is retried once the engine changed. None: parked "
            "before versions were recorded (treated as an older engine)."
        ),
    )
    parked_at: AwareDatetime = Field(default_factory=utc_now)


class ScreeningReason(ContractModel):
    """One screening rule result with its explanation (PR-6)."""

    code: ScreenCode
    detail: str = ""


class Observation(ContractModel):
    """A ghost/repost observation attached to an opportunity (BF20)."""

    kind: ObservationKind
    detail: str = ""
    observed_at: AwareDatetime = Field(default_factory=utc_now)


class ScreeningDecision(ContractModel):
    """The outcome of screening one posting for one member (A4, A8, LOC1-LOC7, BF13-BF17)."""

    eligible: bool
    outcome: LifecycleState
    reasons: list[ScreeningReason] = Field(default_factory=list[ScreeningReason])
    observations: list[Observation] = Field(default_factory=list[Observation])
    stack_match: float | None = Field(default=None, ge=0.0, le=1.0, description="BF15 score.")
    park: ParkInfo | None = Field(
        default=None, description="Set when screening cannot decide, e.g. LOC5."
    )
    decided_at: AwareDatetime = Field(default_factory=utc_now)

    @model_validator(mode="after")
    def _consistent(self) -> Self:
        if self.outcome not in SCREENED_STATES:
            msg = f"screening outcome must be one of {sorted(SCREENED_STATES)}"
            raise ValueError(msg)
        if self.eligible != (self.outcome is LifecycleState.SCREENED_ELIGIBLE):
            msg = "eligible must be True exactly when outcome is screened_eligible"
            raise ValueError(msg)
        return self


# --------------------------------------------------------------------------- opportunity


class Opportunity(ContractModel):
    """The single per-member record for one job (E1), as seen by every module."""

    id: OpportunityId
    member_id: MemberId
    identity: IdentityKey
    posting: JobPosting
    state: LifecycleState = LifecycleState.DISCOVERED
    parked: ParkInfo | None = None
    screening: ScreeningDecision | None = None
    ats_score: float | None = Field(default=None, ge=0.0, le=100.0)
    resume_sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    fact_bank_version: int | None = Field(default=None, ge=1)
    applied_at: AwareDatetime | None = None
    last_signal_at: AwareDatetime | None = None
    next_action: str | None = None
    created_at: AwareDatetime = Field(default_factory=utc_now)
    updated_at: AwareDatetime = Field(default_factory=utc_now)

    @property
    def is_parked(self) -> bool:
        """True while the opportunity waits for the member (E2)."""
        return self.parked is not None


class LifecycleEvent(ContractModel):
    """One recorded lifecycle move, with its reason (E2, PR-6, R3)."""

    member_id: MemberId
    opportunity_id: OpportunityId
    from_state: LifecycleState
    to_state: LifecycleState
    reason: str
    actor: str = Field(description="Who caused it: 'engine', 'mail', 'browser', 'member:<id>'.")
    at: AwareDatetime = Field(default_factory=utc_now)


class UpsertResult(ContractModel):
    """Result of :meth:`OpportunityStore.upsert_posting` (X8 dedup)."""

    opportunity: Opportunity
    created: bool = Field(description="True when a new opportunity was created.")
    merged_sources: bool = Field(
        default=False, description="True when new source refs were merged into an existing one."
    )


@runtime_checkable
class OpportunityStore(Protocol):
    """Member-scoped persistence of opportunities (E1, E2, X8, TM2, R3).

    Implemented by ``snoozehire.store`` (core). Every method takes the calling member's
    ID and must never return or change another member's data (TM2, TM9).
    """

    async def get(self, member_id: MemberId, opportunity_id: OpportunityId) -> Opportunity | None:
        """Return one opportunity of ``member_id``, or None."""
        ...

    async def find_by_identity(
        self, member_id: MemberId, identity: IdentityKey
    ) -> Opportunity | None:
        """Return the opportunity whose identity :meth:`IdentityKey.matches` ``identity``."""
        ...

    async def upsert_posting(self, member_id: MemberId, posting: JobPosting) -> UpsertResult:
        """Create an opportunity for ``posting`` or merge it into the matching one (X8)."""
        ...

    async def list_for_member(
        self,
        member_id: MemberId,
        *,
        states: Collection[LifecycleState] | None = None,
        parked: bool | None = None,
        limit: int = 100,
        offset: int = 0,
        oldest_first: bool = False,
    ) -> list[Opportunity]:
        """List the member's opportunities, newest first (``oldest_first``: by creation
        time ascending, for fair due-job selection), optionally filtered."""
        ...

    async def transition(
        self,
        member_id: MemberId,
        opportunity_id: OpportunityId,
        to_state: LifecycleState,
        *,
        reason: str,
        actor: str,
        at: AwareDatetime | None = None,
    ) -> LifecycleEvent:
        """Move to ``to_state`` if :func:`can_transition` allows it, else raise
        :class:`snoozehire.contracts.errors.InvalidTransition` (E2, R3).

        ``at`` back-dates the event (and ``applied_at`` for a submitted state), for
        imported history such as ON10 prior applications; it defaults to now."""
        ...

    async def park(
        self, member_id: MemberId, opportunity_id: OpportunityId, info: ParkInfo
    ) -> Opportunity:
        """Mark the opportunity parked with ``info`` (E2, B6)."""
        ...

    async def unpark(
        self, member_id: MemberId, opportunity_id: OpportunityId, *, resolution: str
    ) -> Opportunity:
        """Clear the parked flag after the member resolved it (H9)."""
        ...

    async def record_screening(
        self,
        member_id: MemberId,
        opportunity_id: OpportunityId,
        decision: ScreeningDecision,
        *,
        filled: JobPosting | None = None,
    ) -> Opportunity:
        """Store the screening decision and move to its outcome state (A4). ``filled`` is
        the same posting read in full (its job page) for a job screened again: its fields
        fill the stored posting's blank ones (X8)."""
        ...

    async def record_preparation(
        self,
        member_id: MemberId,
        opportunity_id: OpportunityId,
        *,
        ats_score: float,
        resume_sha256: str,
        fact_bank_version: int,
    ) -> Opportunity:
        """Link the chosen tailored resume to the opportunity (C10): its combined ATS
        score, the artifact's SHA-256 and the fact-bank version it was built from.

        The browser's ATS gate compares these with the resume about to be uploaded
        before ``submit_application`` may press Submit (ADR-0005)."""
        ...

    async def set_apply_route(
        self, member_id: MemberId, opportunity_id: OpportunityId, route: ApplyRoute
    ) -> Opportunity:
        """Replace the posting's apply route: the engine found mid-run that the job
        applies on the company's own site (LinkedIn's "Apply on company website", B1)."""
        ...

    async def record_signal(
        self,
        member_id: MemberId,
        opportunity_id: OpportunityId,
        *,
        at: AwareDatetime,
        next_action: str | None = None,
    ) -> Opportunity:
        """Set ``last_signal_at`` (and ``next_action`` when given) from an inbox or reply
        signal (E7 sheet columns, BF23). The lifecycle state is not changed."""
        ...

    async def history(
        self, member_id: MemberId, opportunity_id: OpportunityId
    ) -> list[LifecycleEvent]:
        """Return the opportunity's lifecycle events, oldest first (PR-6)."""
        ...
