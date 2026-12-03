"""Source and apply adapter contracts (X1, X2, X4, X5, X6, X7, R2, R4, B1, B2, BF1, BF2,
BF5, BF16, ADR-0005).

A **source adapter** discovers postings and returns normalised :class:`JobPosting`
records (X1). An **apply adapter** (tier 1, deterministic) runs
``detect -> fill -> submit -> verify`` on one portal (X2) through a gated
:class:`ApplySession`: it never touches the raw browser, so the submit gate, domain
pinning and the BF2 backstop always apply (ADR-0005).

Adapters declare the :data:`CONTRACT_VERSION` they implement (X5) and ship offline
fixtures and tests (X4).
"""

from __future__ import annotations

from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import Final, Protocol, Self, runtime_checkable

from pydantic import AwareDatetime, Field, model_validator

from ._base import ContractModel, Identifier, MemberId, OpportunityId, utc_now
from .errors import FailureKind
from .jobs import ApplyRoute, JobPosting, ParkInfo, PortalKind, SourceKind
from .policy import IdempotencyKey, PolicyService
from .resume import AnswerProvider, Level, ResumeArtifact, ScreeningQuestion
from .tools import (
    ActInput,
    ActOutput,
    EvidenceKind,
    EvidenceRef,
    ExtractInput,
    ExtractOutput,
    FillCredentialInput,
    FillOtpInput,
    FillOtpOutput,
    ObserveInput,
    ObserveOutput,
    SubmitApplicationInput,
    SubmitApplicationOutput,
    ToolContext,
    ToolOk,
)

__all__ = [
    "CONTRACT_VERSION",
    "AdapterHealth",
    "AdapterHealthStatus",
    "AdapterProposal",
    "ApplyAdapter",
    "ApplyContext",
    "ApplyJob",
    "ApplyOutcome",
    "ApplySession",
    "ApplyStatus",
    "DiscoveryResult",
    "DiscoveryStatus",
    "FillReport",
    "JdEnricher",
    "PostingExtra",
    "ProposalStatus",
    "RunContexts",
    "SearchQuery",
    "SessionFactory",
    "SourceAdapter",
    "SourceContext",
]

CONTRACT_VERSION = "1.0"
"""Adapter contract version (X5). Minor bumps are backwards compatible."""


# --------------------------------------------------------------------------- sources (X1)


class SearchQuery(ContractModel):
    """One saved search, resolved for a source (A1, A2, LOC6, BF22)."""

    name: str = Field(min_length=1)
    keywords: list[str] = Field(default_factory=list[str])
    locations: list[str] = Field(default_factory=list[str])
    remote: bool | None = None
    recency_days: int | None = Field(default=None, ge=1, le=90)
    recency_hours: int | None = Field(
        default=None,
        ge=1,
        le=72,
        description="A window in hours that overrides recency_days where the source can "
        "filter that finely (the fresh-jobs run); others use one day.",
    )
    levels: list[Level] = Field(default_factory=list[Level])
    pages: int = Field(default=1, ge=1, le=40, description="Result pages to read (A2).")
    companies: list[str] = Field(
        default_factory=list[str], description="Target companies for ATS board APIs (BF22)."
    )
    extras: dict[str, str] = Field(default_factory=dict[str, str])


class DiscoveryStatus(StrEnum):
    """Outcome of one discovery call; ``blocked`` is never confused with zero (BF16)."""

    OK = "ok"
    ZERO_RESULTS = "zero_results"
    BLOCKED = "blocked"
    BUDGET_EXHAUSTED = "budget_exhausted"
    ERROR = "error"


class DiscoveryResult(ContractModel):
    """What a source adapter found (X1, BF16)."""

    source: str
    status: DiscoveryStatus
    postings: list[JobPosting] = Field(default_factory=list[JobPosting])
    pages_fetched: int = Field(default=0, ge=0)
    actions_used: int = Field(default=0, ge=0, description="LinkedIn page actions charged (S1).")
    detail: str = ""

    @model_validator(mode="after")
    def _zero_means_empty(self) -> Self:
        if self.status is DiscoveryStatus.ZERO_RESULTS and self.postings:
            msg = "zero_results must not carry postings"
            raise ValueError(msg)
        return self


@dataclass(frozen=True, slots=True)
class SourceContext:
    """Services a source adapter may use during one discovery call.

    LinkedIn sources must charge every page action through ``policy`` (S1).
    """

    member_id: MemberId
    policy: PolicyService
    now: datetime
    dry_run: bool = False


@runtime_checkable
class SourceAdapter(Protocol):
    """Discovers postings from one source (X1, X5)."""

    @property
    def name(self) -> str:
        """Unique adapter name, e.g. ``"linkedin_search"``."""
        ...

    @property
    def kind(self) -> SourceKind:
        """The source kind recorded on every :class:`SourceRef` it emits."""
        ...

    @property
    def contract_version(self) -> str:
        """The :data:`CONTRACT_VERSION` this adapter implements (X5)."""
        ...

    async def discover(self, query: SearchQuery, ctx: SourceContext) -> DiscoveryResult:
        """Run ``query`` and return normalised postings; never raises for blocks (BF16)."""
        ...


# --------------------------------------------------------------------------- apply (X2)


class ApplyJob(ContractModel):
    """Everything an apply adapter needs about one job (X2, C10)."""

    member_id: MemberId
    opportunity_id: OpportunityId
    posting: JobPosting
    apply_url: str
    portal: PortalKind
    allowed_hosts: list[str] = Field(min_length=1, description="Pinned domains (ADR-0005).")
    approved_hosts: list[str] = Field(
        default_factory=list[str],
        description=(
            "The part of ``allowed_hosts`` the member allowed for this employer (approve "
            "once): a sign-in there uses the employer site's portal account."
        ),
    )
    idempotency_key: IdempotencyKey
    resume: ResumeArtifact
    cover_letter: ResumeArtifact | None = None
    country: str | None = Field(default=None, pattern=r"^[A-Z]{2}$")
    dry_run: bool = Field(default=False, description="Everything except submit (H4).")


class ApplyStatus(StrEnum):
    """Defined outcomes of an apply attempt (X2, BF2, H4)."""

    SUBMITTED = "submitted"
    SUBMITTED_UNPLANNED = "submitted_unplanned"
    UNKNOWN = "unknown"
    READY = "ready"
    PARKED = "parked"
    FAILED = "failed"
    CLOSED = "closed"


class ApplyOutcome(ContractModel):
    """The result of an apply attempt (X2). ``submitted`` needs a detected confirmation
    URL or text (BF2); otherwise the result is ``unknown``."""

    status: ApplyStatus
    reason: str = ""
    park: ParkInfo | None = None
    failure: FailureKind | None = None
    confirmation_url: str | None = None
    confirmation_text: str | None = None
    evidence: list[EvidenceRef] = Field(default_factory=list[EvidenceRef])
    steps: int = Field(default=0, ge=0)
    finished_at: AwareDatetime = Field(default_factory=utc_now)
    adapter: str | None = Field(
        default=None,
        max_length=128,
        description=(
            "The tier-1 adapter that ran (or ``tier2`` for the generic model run), set by "
            "the engine's apply executor for the R4 adapter health and H7 auto-pause."
        ),
    )
    moved_to: ApplyRoute | None = Field(
        default=None,
        description=(
            "Set when the engine found mid-run that the job applies on the company's own "
            'site (LinkedIn\'s "Apply on company website", B1) and ran it there: the '
            "route to store on the opportunity."
        ),
    )

    @model_validator(mode="after")
    def _consistent(self) -> Self:
        submitted = {ApplyStatus.SUBMITTED, ApplyStatus.SUBMITTED_UNPLANNED}
        if self.status in submitted and not (self.confirmation_url or self.confirmation_text):
            msg = "a submitted outcome needs confirmation_url or confirmation_text (BF2)"
            raise ValueError(msg)
        if (self.status is ApplyStatus.PARKED) != (self.park is not None):
            msg = "park info is required for, and only for, a parked outcome"
            raise ValueError(msg)
        if (self.status is ApplyStatus.FAILED) != (self.failure is not None):
            msg = "failure kind is required for, and only for, a failed outcome (BF9)"
            raise ValueError(msg)
        return self


class FillReport(ContractModel):
    """What ``fill`` achieved before submit (A5, ON8, BF7, BF11)."""

    fields_filled: int = Field(default=0, ge=0)
    unanswered: list[ScreeningQuestion] = Field(default_factory=list[ScreeningQuestion])
    ready_to_submit: bool = False
    park: ParkInfo | None = None
    evidence: list[EvidenceRef] = Field(default_factory=list[EvidenceRef])

    @model_validator(mode="after")
    def _ready_means_clean(self) -> Self:
        if self.ready_to_submit and (self.unanswered or self.park is not None):
            msg = "ready_to_submit cannot be True with unanswered questions or a park"
            raise ValueError(msg)
        return self


@runtime_checkable
class ApplySession(Protocol):
    """The gated browser handle for one job (ADR-0005). Implemented by the browser module.

    Every method enforces domain pinning; ``act`` refuses Submit-like controls and Enter
    in fields and runs the BF2 backstop afterwards; ``submit_application`` is the only
    way to submit; secrets are typed by the engine and never returned (SEC1).
    """

    @property
    def member_id(self) -> MemberId:
        """The member this session belongs to (TM9)."""
        ...

    @property
    def opportunity_id(self) -> OpportunityId:
        """The opportunity this session works on."""
        ...

    async def current_url(self) -> str:
        """The page URL now."""
        ...

    async def goto(self, url: str) -> None:
        """Navigate; raises :class:`~snoozehire.contracts.errors.DomainNotAllowed`."""
        ...

    async def html(self) -> str:
        """The current page HTML (untrusted, S3)."""
        ...

    async def observe(self, request: ObserveInput) -> ObserveOutput:
        """Accessibility snapshot with refs."""
        ...

    async def act(self, request: ActInput) -> ActOutput:
        """One gated action, followed by the BF2 backstop."""
        ...

    async def extract(self, request: ExtractInput) -> ExtractOutput:
        """Structured fields from the page."""
        ...

    async def fill_credential(self, request: FillCredentialInput) -> ToolOk:
        """Type a portal credential from the vault (B5, SEC1)."""
        ...

    async def fill_otp(self, request: FillOtpInput) -> FillOtpOutput:
        """Fetch and type the email OTP (B4, BF4)."""
        ...

    async def submit_application(self, request: SubmitApplicationInput) -> SubmitApplicationOutput:
        """Press Submit after the idempotency, caps, kill-switch, ATS and evidence checks."""
        ...

    async def save_evidence(self, kind: EvidenceKind, label: str) -> EvidenceRef:
        """Capture evidence with secrets masked (BF3)."""
        ...


@dataclass(frozen=True, slots=True)
class ApplyContext:
    """Everything an apply adapter gets for one attempt."""

    job: ApplyJob
    session: ApplySession
    answers: AnswerProvider
    policy: PolicyService


@runtime_checkable
class ApplyAdapter(Protocol):
    """A tier-1 deterministic portal adapter: detect -> fill -> submit -> verify (X2).

    ``name``, ``portal`` and ``contract_version`` are read-only properties, so an
    implementation cannot satisfy them with ``ClassVar`` attributes directly. The
    shipped adapters keep ``adapter_name`` / ``portal_kind`` ClassVars and expose them
    through properties (``snoozehire.adapters.base``); new adapters should do the same."""

    @property
    def name(self) -> str:
        """Unique adapter name, e.g. ``"greenhouse"``."""
        ...

    @property
    def portal(self) -> PortalKind:
        """The portal this adapter handles."""
        ...

    @property
    def contract_version(self) -> str:
        """The :data:`CONTRACT_VERSION` this adapter implements (X5)."""
        ...

    def detect(self, url: str, html: str | None = None) -> float:
        """Confidence 0.0-1.0 that this adapter handles ``url`` (B1)."""
        ...

    async def fill(self, ctx: ApplyContext) -> FillReport:
        """Fill the form from standing answers and upload the resume (A5). Parks on
        unknown questions or sensitive fields instead of guessing (BF7, BF11)."""
        ...

    async def submit(self, ctx: ApplyContext) -> ApplyOutcome:
        """Submit through ``ctx.session.submit_application`` only (ADR-0005, R1)."""
        ...

    async def verify(self, ctx: ApplyContext) -> ApplyOutcome:
        """Confirm the submitted state from the page (A6, BF2); never resubmits."""
        ...


# --------------------------------------------------------------------------- health, learning


class AdapterHealthStatus(StrEnum):
    """Portal status matrix values (X7, R4)."""

    WORKING = "working"
    DEGRADED = "degraded"
    BROKEN = "broken"
    UNTESTED = "untested"


class AdapterHealth(ContractModel):
    """Health of one adapter, feeding the status matrix (R4, X7)."""

    adapter: str
    status: AdapterHealthStatus = AdapterHealthStatus.UNTESTED
    consecutive_failures: int = Field(default=0, ge=0)
    last_success_at: AwareDatetime | None = None
    last_failure_at: AwareDatetime | None = None
    last_verified_at: AwareDatetime | None = None


class ProposalStatus(StrEnum):
    """Review state of a proposed adapter or playbook change (X6)."""

    PROPOSED = "proposed"
    ACCEPTED = "accepted"
    REJECTED = "rejected"


class AdapterProposal(ContractModel):
    """A proposed tier-1 adapter or playbook update from a tier-2 trace (X6, B2).

    It is only ever offered as a reviewable diff; nothing applies it automatically (S3).
    """

    id: Identifier
    member_id: MemberId
    adapter: str
    portal_host: str
    diff: str = Field(description="Unified diff against the repository.")
    trace: list[str] = Field(default_factory=list[str], description="Masked action trace.")
    status: ProposalStatus = ProposalStatus.PROPOSED
    created_at: AwareDatetime = Field(default_factory=utc_now)


# --------------------------------------------------------------------------- integration seams


class PostingExtra:
    """Shared :attr:`JobPosting.extras` keys, so discovery, browser, spine and outreach
    agree on their names (X1, X8). Values are JSON scalars."""

    LINKEDIN_JOB_ID: Final = "linkedin_job_id"
    JD_FETCHED: Final = "jd_fetched"
    EASY_APPLY: Final = "easy_apply"
    CLOSED: Final = "closed"
    REPOSTED: Final = "reposted"
    PRIOR_APPLIED_AT: Final = "prior_applied_at"
    CONTACT_EMAIL: Final = "contact_email"
    COMPANY_DOMAIN: Final = "company_domain"
    POSTER_NAME: Final = "poster_name"
    POSTER_COMPANY: Final = "poster_company"


@runtime_checkable
class JdEnricher(Protocol):
    """A source that can fetch the full JD of a posting it recognises (A3, BF21)."""

    def can_enrich(self, posting: JobPosting) -> bool:
        """True when this source can open ``posting``'s job page."""
        ...

    async def enrich(self, posting: JobPosting, ctx: SourceContext) -> JobPosting:
        """Return ``posting`` with its JD and apply route filled in. Budgeted sources
        charge the policy layer first and raise when it refuses (S1)."""
        ...


@runtime_checkable
class SessionFactory(Protocol):
    """Opens the gated browser session for one job (browser module, ADR-0005)."""

    def open(self, job: ApplyJob) -> AbstractAsyncContextManager[ApplySession]:
        """Return a context manager yielding the session; closing it frees the page."""
        ...


@runtime_checkable
class RunContexts(Protocol):
    """Finds the calling run's gated session from a verified :class:`ToolContext`, so
    browser, mail and resume tool handlers act only on that run's job (TM9).

    Handlers must get the session through this lookup, never from member or
    opportunity arguments in the tool input."""

    def session(self, ctx: ToolContext) -> ApplySession:
        """Return the run's session; raises ``ToolAuthError`` when the token has no
        active run or the run has no session."""
        ...
