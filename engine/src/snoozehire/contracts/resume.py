"""Profile, fact bank, tailoring, scoring and provenance (ON2-ON5, ON8, ON9, ON11, C1-C11,
BF8, BF10-BF13, BF18, BF19, QA1, QA4, PR-1).

The truthfulness guarantee is structural: a :class:`TailoredResume` is made of
:class:`TailoredLine` objects that each cite :class:`FactBankItem` IDs, so the
:class:`FabricationChecker` can verify every line mechanically (C3, S2, QA1).

The ATS loop itself (max 3 rounds, target 90, early stop on genuine gaps, best
version, provenance) is run by the spine (C5-C7, C10); this module defines the parts it
calls: :class:`JdExtractor`, :class:`Tailorer`, :class:`Scorer` (deterministic, no LLM),
:class:`Evaluator` (a separate model run; the tailor never grades itself, C4),
:class:`Renderer` and :class:`ParseChecker`.
"""

from __future__ import annotations

from collections.abc import Iterator, Sequence
from enum import StrEnum
from pathlib import Path
from typing import Protocol, Self, runtime_checkable

from pydantic import AwareDatetime, EmailStr, Field, NonNegativeFloat, model_validator

from ._base import ContractModel, Identifier, MemberId, OpportunityId, utc_now
from .driver import BrainDriver, Usage
from .jobs import JobPosting, Salary, WorkMode

__all__ = [
    "Answer",
    "AnswerProvider",
    "AnswerSource",
    "AnswerValue",
    "ContactInfo",
    "EvaluationReport",
    "Evaluator",
    "FabricationCheck",
    "FabricationChecker",
    "FabricationViolation",
    "FabricationViolationKind",
    "FactBank",
    "FactBankItem",
    "FactBankProvider",
    "FactKind",
    "FactSource",
    "FieldType",
    "ImportFormat",
    "IterationRecord",
    "JdExtraction",
    "JdExtractor",
    "Level",
    "LoopStopReason",
    "MemberProfiles",
    "OutputFormat",
    "ParseCheck",
    "ParseChecker",
    "Profile",
    "ProfileProvider",
    "ProfileSource",
    "Provenance",
    "ProvenanceStore",
    "QaEntry",
    "QaOrigin",
    "QuestionKey",
    "Renderer",
    "ResumeArtifact",
    "ResumeSection",
    "ResumeTrack",
    "RubricItem",
    "ScoreReport",
    "Scorer",
    "ScreeningQuestion",
    "TailorRequest",
    "TailoredLine",
    "TailoredResume",
    "Tailorer",
    "WorkAuthorization",
]


# --------------------------------------------------------------------------- enums


class ImportFormat(StrEnum):
    """Resume formats accepted by import (ON2)."""

    PDF = "pdf"
    DOCX = "docx"
    LATEX = "latex"
    MARKDOWN = "markdown"
    TEXT = "text"
    MANUAL = "manual"


class OutputFormat(StrEnum):
    """Rendered resume formats (C11)."""

    PDF = "pdf"
    DOCX = "docx"


class FactKind(StrEnum):
    """Kinds of fact-bank item (ON2, ON9)."""

    CONTACT = "contact"
    SUMMARY = "summary"
    ROLE = "role"
    BULLET = "bullet"
    SKILL = "skill"
    METRIC = "metric"
    EDUCATION = "education"
    PROJECT = "project"
    CERTIFICATION = "certification"
    LINK = "link"
    OPEN_SOURCE = "open_source"
    AWARD = "award"


class Level(StrEnum):
    """SDE level ladder (ON9, A4)."""

    INTERN = "intern"
    NEW_GRAD = "new_grad"
    SDE_1 = "sde_1"
    SDE_2 = "sde_2"
    SDE_3 = "sde_3"
    SENIOR = "senior"
    STAFF = "staff"
    PRINCIPAL = "principal"


class FieldType(StrEnum):
    """Form field types a screening question can have (A5, ON8)."""

    TEXT = "text"
    TEXTAREA = "textarea"
    NUMBER = "number"
    DATE = "date"
    SELECT = "select"
    RADIO = "radio"
    CHECKBOX = "checkbox"
    MULTISELECT = "multiselect"
    FILE = "file"


class AnswerSource(StrEnum):
    """Where an answer came from (ON3, ON8, BF10, BF12, BF13)."""

    STANDING_ANSWER = "standing_answer"
    QA_BANK = "qa_bank"
    PROFILE = "profile"
    FACT_BANK = "fact_bank"
    CONVERTED = "converted"
    DEFAULT = "default"
    JOB = "job"
    """A fact of the job itself, e.g. where the engine found it ("How did you hear...")."""
    MAPPED = "mapped"
    """A new wording mapped by the model to one of the member's existing answers (ADR-0012):
    the value still comes from the member's own data."""
    AI_CHOSEN = "ai_chosen"
    """A preference question (never a fact) the model answered itself; saved to the Q&A
    bank flagged for the member's review (ADR-0012)."""


class QaOrigin(StrEnum):
    """Who gave a Q&A-bank entry its answer (ADR-0012)."""

    MEMBER = "member"
    MAPPED = "mapped"
    """A wording alias of another answer slot (``alias_of``), learnt from a lookup."""
    AI_CHOSEN = "ai_chosen"
    """A preference answer the model chose; ``review`` until the member confirms it."""


class FabricationViolationKind(StrEnum):
    """What the machine fabrication check found (C3, BF8)."""

    UNMAPPED_LINE = "unmapped_line"
    UNKNOWN_FACT_ID = "unknown_fact_id"
    NEW_SKILL = "new_skill"
    NEW_METRIC = "new_metric"
    NEW_TITLE = "new_title"
    NEW_DATE = "new_date"
    ALTERED_LOCKED_FACT = "altered_locked_fact"
    BANNED_WORD = "banned_word"


class LoopStopReason(StrEnum):
    """Why the ATS loop stopped (C5, C6, C7)."""

    TARGET_REACHED = "target_reached"
    MAX_ITERATIONS = "max_iterations"
    GENUINE_GAPS_ONLY = "genuine_gaps_only"
    FABRICATION_FAILED = "fabrication_failed"
    BUDGET_EXCEEDED = "budget_exceeded"
    ERROR = "error"


# --------------------------------------------------------------------------- profile


class ContactInfo(ContractModel):
    """Member contact details shown on the resume and forms (ON3)."""

    full_name: str = Field(min_length=1)
    email: EmailStr
    phone: str | None = None
    city: str | None = None
    country: str | None = Field(default=None, pattern=r"^[A-Z]{2}$")
    links: dict[str, str] = Field(
        default_factory=dict[str, str],
        description="e.g. {'github': ..., 'linkedin': ..., 'portfolio': ...} (ON9).",
    )


class WorkAuthorization(ContractModel):
    """Work authorisation for one country, answered in BF13 order:
    sponsorship -> authorised -> citizenship (ON4, BF13, A4)."""

    country: str = Field(pattern=r"^[A-Z]{2}$")
    needs_sponsorship: bool
    authorized: bool
    citizen: bool = False
    notes: str = ""


class Profile(ContractModel):
    """The member's versioned profile and standing answers (ON3, ON4, ON9, ON11)."""

    member_id: MemberId
    version: int = Field(ge=1)
    contact: ContactInfo
    level: Level | None = None
    work_authorization: list[WorkAuthorization] = Field(default_factory=list[WorkAuthorization])
    notice_period_days: int | None = Field(default=None, ge=0)
    current_pay: Salary | None = None
    expected_pay: Salary | None = None
    willing_to_relocate: bool = False
    preferred_cities: list[str] = Field(default_factory=list[str])
    standing_answers: dict[str, str] = Field(
        default_factory=dict[str, str],
        description="Normalised question key -> answer (ON3). EEO keys default to "
        "'prefer not to say' (ON3).",
    )
    updated_at: AwareDatetime = Field(default_factory=utc_now)

    def authorization_for(self, country: str) -> WorkAuthorization | None:
        """Return the work authorisation recorded for ``country`` (BF13), if any."""
        code = country.upper()
        return next((w for w in self.work_authorization if w.country == code), None)


# --------------------------------------------------------------------------- fact bank


class FactSource(ContractModel):
    """Where a fact came from in the member's own documents (ON2)."""

    file_name: str
    format: ImportFormat
    locator: str = Field(default="", description="Page/line/section, e.g. 'p1:l14'.")
    excerpt: str = Field(default="", description="The original text the fact came from.")


class FactBankItem(ContractModel):
    """One atomic fact: a role, bullet, skill, metric, date... (ON2, C3)."""

    id: Identifier
    kind: FactKind
    text: str = Field(min_length=1)
    parent_id: Identifier | None = Field(default=None, description="e.g. bullet -> its role.")
    skills: list[str] = Field(default_factory=list[str])
    start: str | None = Field(default=None, pattern=r"^\d{4}(-\d{2})?$")
    end: str | None = Field(default=None, pattern=r"^(\d{4}(-\d{2})?|present)$")
    years: NonNegativeFloat | None = Field(default=None, description="Years of use (ON9).")
    locked: bool = Field(
        default=False,
        description="Titles, metrics and dates that must be reproduced verbatim (BF8).",
    )
    source: FactSource


class FactBank(ContractModel):
    """A versioned, member-owned bank of facts (ON2, ON11). Tailoring may only use these."""

    member_id: MemberId
    version: int = Field(ge=1)
    items: list[FactBankItem] = Field(default_factory=list[FactBankItem])
    created_at: AwareDatetime = Field(default_factory=utc_now)

    @model_validator(mode="after")
    def _unique_ids(self) -> Self:
        seen: set[str] = set()
        for item in self.items:
            if item.id in seen:
                msg = f"duplicate fact id {item.id!r}"
                raise ValueError(msg)
            seen.add(item.id)
        return self

    @property
    def ids(self) -> frozenset[str]:
        """All fact IDs."""
        return frozenset(item.id for item in self.items)

    def get(self, fact_id: str) -> FactBankItem | None:
        """Return the fact with ``fact_id``, or None."""
        return next((item for item in self.items if item.id == fact_id), None)

    def skills(self) -> frozenset[str]:
        """Every skill named anywhere in the bank, lower-cased (C7 genuine-gap check)."""
        names: set[str] = set()
        for item in self.items:
            names.update(s.strip().lower() for s in item.skills if s.strip())
            if item.kind is FactKind.SKILL:
                names.add(item.text.strip().lower())
        return frozenset(names)


class ResumeTrack(ContractModel):
    """A resume track, e.g. backend or AI, with selection rules (ON5, C2)."""

    id: Identifier
    name: str
    include_keywords: list[str] = Field(default_factory=list[str])
    exclude_keywords: list[str] = Field(default_factory=list[str])
    fact_ids: list[Identifier] = Field(
        default_factory=list[Identifier], description="Preferred facts, in order."
    )
    default: bool = False


# --------------------------------------------------------------------------- JD, tailoring


class JdExtraction(ContractModel):
    """Structured fields pulled from a JD (C1, QA4)."""

    title: str
    company: str
    level: Level | None = None
    years_min: NonNegativeFloat | None = None
    years_max: NonNegativeFloat | None = None
    required_skills: list[str] = Field(default_factory=list[str])
    nice_to_have_skills: list[str] = Field(default_factory=list[str])
    synonyms: dict[str, list[str]] = Field(default_factory=dict[str, list[str]])
    keywords: list[str] = Field(default_factory=list[str])
    locations: list[str] = Field(default_factory=list[str])
    work_mode: WorkMode = WorkMode.UNKNOWN
    language: str | None = Field(default=None, description="ISO 639-1 (LOC7).")
    required_spoken_languages: list[str] = Field(default_factory=list[str])
    salary: Salary | None = None
    clearance_required: bool = False

    @model_validator(mode="after")
    def _years(self) -> Self:
        if (
            self.years_min is not None
            and self.years_max is not None
            and self.years_min > self.years_max
        ):
            msg = "years_min must not exceed years_max"
            raise ValueError(msg)
        return self


class TailoredLine(ContractModel):
    """One output line and the fact IDs it is built from (C3: machine-checkable)."""

    text: str = Field(min_length=1)
    fact_ids: list[Identifier] = Field(min_length=1)


class ResumeSection(ContractModel):
    """A titled resume section (e.g. Experience, Skills)."""

    name: str = Field(min_length=1)
    lines: list[TailoredLine] = Field(default_factory=list[TailoredLine])


class TailoredResume(ContractModel):
    """A tailored resume built only from fact-bank items (C3, C9 for cover letters)."""

    member_id: MemberId
    opportunity_id: OpportunityId | None = None
    track_id: Identifier | None = None
    fact_bank_version: int = Field(ge=1)
    iteration: int = Field(ge=1, le=10)
    sections: list[ResumeSection] = Field(default_factory=list[ResumeSection])
    target_keywords: list[str] = Field(
        default_factory=list[str],
        description=(
            "Every JD term the round targeted: required and nice-to-have skills, keywords "
            "and the retry targets. The fabrication checker scans the resume for these "
            "terms and blocks any the fact bank lacks, including short ambiguous ones "
            "such as Go or R (C3)."
        ),
    )

    def lines(self) -> Iterator[TailoredLine]:
        """Iterate over every line in section order."""
        for section in self.sections:
            yield from section.lines

    def cited_fact_ids(self) -> frozenset[str]:
        """Every fact ID any line cites."""
        return frozenset(fid for line in self.lines() for fid in line.fact_ids)

    def plain_text(self) -> str:
        """The resume as plain text (section headings and lines), for the scorer."""
        parts: list[str] = []
        for section in self.sections:
            parts.append(section.name)
            parts.extend(line.text for line in section.lines)
        return "\n".join(parts)


class TailorRequest(ContractModel):
    """Input to one tailoring round (C3, C5, C7)."""

    member_id: MemberId
    opportunity_id: OpportunityId | None = None
    fact_bank: FactBank
    jd: JdExtraction
    track: ResumeTrack | None = None
    iteration: int = Field(ge=1, le=10)
    previous: TailoredResume | None = None
    target_keywords: list[str] = Field(
        default_factory=list[str],
        description="Missing keywords the master resume already has (BF18): the only "
        "truthful targets for a retry.",
    )
    feedback: str = Field(default="", description="Evaluator feedback from the last round.")


class FabricationViolation(ContractModel):
    """One problem found by the fabrication check (C3, BF8)."""

    kind: FabricationViolationKind
    line: str
    detail: str = ""


class FabricationCheck(ContractModel):
    """Result of the machine fabrication check (C3, BF8, QA1). Must pass to submit."""

    passed: bool
    violations: list[FabricationViolation] = Field(default_factory=list[FabricationViolation])

    @model_validator(mode="after")
    def _passed_iff_clean(self) -> Self:
        if self.passed == bool(self.violations):
            msg = "passed must be True exactly when there are no violations"
            raise ValueError(msg)
        return self


# --------------------------------------------------------------------------- scoring


class ScoreReport(ContractModel):
    """Deterministic ATS score of one resume against one JD (C4, BF18). No LLM involved."""

    total: float = Field(ge=0.0, le=100.0)
    components: dict[str, float] = Field(
        default_factory=dict[str, float],
        description="Per-component scores 0-100: keywords, skills, title, sections, dates.",
    )
    weights: dict[str, float] = Field(default_factory=dict[str, float])
    matched_keywords: list[str] = Field(default_factory=list[str])
    missing_keywords: list[str] = Field(default_factory=list[str])
    missing_in_master: list[str] = Field(
        default_factory=list[str],
        description="Missing from this resume but present in the fact bank (BF18).",
    )
    genuine_gaps: list[str] = Field(
        default_factory=list[str],
        description="Required skills absent from the whole fact bank (C7).",
    )
    parse_ok: bool = True
    scorer_version: str = "1"


class RubricItem(ContractModel):
    """One criterion of the recruiter rubric (C4)."""

    name: str
    score: float = Field(ge=0.0)
    max_score: float = Field(gt=0.0)
    comment: str = ""


class EvaluationReport(ContractModel):
    """LLM recruiter-rubric evaluation from a run separate from the tailor (C4)."""

    score: float = Field(ge=0.0, le=100.0)
    rubric: list[RubricItem] = Field(default_factory=list[RubricItem])
    summary: str = ""
    concerns: list[str] = Field(default_factory=list[str])


class ParseCheck(ContractModel):
    """Result of parsing a rendered file back with an open parser (C8, BF19)."""

    extractable: bool
    reading_order_ok: bool
    contact_found: bool
    headings_found: list[str] = Field(default_factory=list[str])
    issues: list[str] = Field(default_factory=list[str])

    @property
    def passed(self) -> bool:
        """True when the file is ATS-parseable (C8)."""
        return self.extractable and self.reading_order_ok and self.contact_found


class ResumeArtifact(ContractModel):
    """A rendered resume file (C10, C11). ``path`` is inside the member's data dir."""

    path: str
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    format: OutputFormat
    template: str = "builtin-ats"
    page_count: int = Field(ge=1)
    parse_check: ParseCheck | None = None
    rendered_at: AwareDatetime = Field(default_factory=utc_now)


class IterationRecord(ContractModel):
    """Everything about one ATS-loop round, kept for provenance (C5, C10)."""

    iteration: int = Field(ge=1, le=10)
    resume: TailoredResume
    ats: ScoreReport
    evaluation: EvaluationReport | None = None
    fabrication: FabricationCheck
    combined_score: float = Field(
        ge=0.0, le=100.0, description="Computed by the spine loop from ats and evaluation."
    )
    artifact: ResumeArtifact | None = None
    usage: Usage = Field(default_factory=Usage)


class Provenance(ContractModel):
    """Which resume went to which company, and why (C10, Q4)."""

    member_id: MemberId
    opportunity_id: OpportunityId
    fact_bank_version: int = Field(ge=1)
    track_id: Identifier | None = None
    jd_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    jd_path: str | None = None
    keywords: list[str] = Field(default_factory=list[str])
    iterations: list[IterationRecord] = Field(min_length=1)
    chosen_iteration: int = Field(ge=1)
    stop_reason: LoopStopReason
    artifact: ResumeArtifact

    @model_validator(mode="after")
    def _chosen_exists(self) -> Self:
        if self.chosen_iteration not in {it.iteration for it in self.iterations}:
            msg = "chosen_iteration must be one of the recorded iterations"
            raise ValueError(msg)
        return self


# --------------------------------------------------------------------------- Q&A bank


class ScreeningQuestion(ContractModel):
    """A question found on an application form (A5, ON8, BF10). ``text`` is untrusted."""

    text: str = Field(min_length=1, max_length=2000)
    key: str = Field(default="", description="Normalised key used for Q&A-bank lookup.")
    field_type: FieldType = FieldType.TEXT
    options: list[str] = Field(default_factory=list[str])
    required: bool = False
    max_length: int | None = Field(default=None, ge=1)
    target: str | None = Field(default=None, description="Element ref or selector to fill.")


type AnswerValue = str | bool | float | list[str]


class Answer(ContractModel):
    """An answer to a screening question, with where it came from (ON8, BF11)."""

    value: AnswerValue
    source: AnswerSource
    confidence: float = Field(default=1.0, ge=0.0, le=1.0)
    question_key: str = ""


class QaEntry(ContractModel):
    """One saved Q&A-bank entry (BF10): list, stats, export and import."""

    key: str = Field(min_length=1)
    question: str
    answer: AnswerValue
    country: str | None = Field(default=None, pattern=r"^[A-Z]{2}$")
    times_used: int = Field(default=0, ge=0)
    created_at: AwareDatetime = Field(default_factory=utc_now)
    updated_at: AwareDatetime = Field(default_factory=utc_now)
    origin: QaOrigin = QaOrigin.MEMBER
    alias_of: str | None = Field(
        default=None,
        description="For a learnt wording alias: the answer slot it maps to "
        "('qa:<key>', 'standing:<key>' or 'field:<name>'), resolved at lookup time so the "
        "alias follows the member's current answer (ADR-0012).",
    )
    review: bool = Field(
        default=False, description="True until the member confirms an AI-chosen answer."
    )


# --------------------------------------------------------------------------- protocols


@runtime_checkable
class FactBankProvider(Protocol):
    """Versioned fact-bank storage (ON2, ON11). Implemented by the resume module."""

    async def latest(self, member_id: MemberId) -> FactBank | None:
        """Return the newest fact bank of ``member_id``, or None before import."""
        ...

    async def get(self, member_id: MemberId, version: int) -> FactBank | None:
        """Return one specific version (C10 provenance)."""
        ...

    async def save(self, fact_bank: FactBank) -> FactBank:
        """Store a new version; returns it with its assigned version number (ON11)."""
        ...


@runtime_checkable
class JdExtractor(Protocol):
    """Turns a posting's JD into :class:`JdExtraction` with a tool-less run (C1, QA4)."""

    async def extract(
        self, member_id: MemberId, posting: JobPosting, driver: BrainDriver
    ) -> JdExtraction:
        """Extract the structured JD fields."""
        ...


@runtime_checkable
class Tailorer(Protocol):
    """Tailors a resume from fact-bank items only, in a fresh run (C2, C3, C9)."""

    async def tailor(self, request: TailorRequest, driver: BrainDriver) -> TailoredResume:
        """Produce one tailoring round. Must not invent facts (C3)."""
        ...


@runtime_checkable
class FabricationChecker(Protocol):
    """Machine check that every line maps to real facts (C3, BF8, QA1)."""

    def check(self, resume: TailoredResume, fact_bank: FactBank) -> FabricationCheck:
        """Return the check result; never raises for content problems."""
        ...


@runtime_checkable
class Scorer(Protocol):
    """Deterministic ATS scorer (C4, BF18). Pure code: no model, no network."""

    def score(self, resume_text: str, jd: JdExtraction, master: FactBank) -> ScoreReport:
        """Score ``resume_text`` against ``jd``; list truthful targets and genuine gaps."""
        ...


@runtime_checkable
class Evaluator(Protocol):
    """LLM recruiter rubric in a run separate from the tailor (C4)."""

    async def evaluate(
        self, resume: TailoredResume, jd: JdExtraction, driver: BrainDriver
    ) -> EvaluationReport:
        """Grade the resume; this run never sees the tailor's context (C4)."""
        ...


@runtime_checkable
class Renderer(Protocol):
    """Renders a tailored resume to PDF or DOCX (C8, C11)."""

    def render(
        self,
        resume: TailoredResume,
        contact: ContactInfo,
        *,
        fmt: OutputFormat,
        out_dir: Path,
        template: str | None = None,
    ) -> ResumeArtifact:
        """Write the file under ``out_dir`` and return its artifact record."""
        ...


@runtime_checkable
class ParseChecker(Protocol):
    """Parses a rendered file back to verify it is ATS-friendly (C8, BF19)."""

    def check(
        self,
        path: Path,
        *,
        expected_contact: ContactInfo | None = None,
        expected_headings: Sequence[str] | None = None,
    ) -> ParseCheck:
        """Return the parse check result. ``expected_headings`` (the rendered section
        order) lets the reading-order check verify that order (BF19)."""
        ...


@runtime_checkable
class AnswerProvider(Protocol):
    """Answers screening questions from standing answers and the Q&A bank (ON3, ON8,
    BF10-BF13). Bound to one member. Returns None when unsure: the caller parks the job,
    it never guesses (BF11)."""

    async def answer(
        self, question: ScreeningQuestion, *, country: str | None = None
    ) -> Answer | None:
        """Return the answer, or None to park as ``needs_answer``."""
        ...


@runtime_checkable
class ProfileSource(Protocol):
    """The member's latest profile (ON3, ON11): contact details for rendering and
    answers. Read-only view used by the spine and outreach."""

    async def latest(self, member_id: MemberId) -> Profile | None:
        """Return the newest profile, or None before setup."""
        ...


@runtime_checkable
class ProfileProvider(ProfileSource, Protocol):
    """Versioned, member-scoped profile storage (ON3, ON11); mirrors
    :class:`FactBankProvider`. Implemented by the resume module (file store) today."""

    async def get(self, member_id: MemberId, version: int) -> Profile | None:
        """Return one specific version."""
        ...

    async def save(self, profile: Profile) -> Profile:
        """Store a new version; returns it with its assigned version number."""
        ...


@runtime_checkable
class MemberProfiles(Protocol):
    """The member's own contact details, e.g. for an outreach signature (O3)."""

    async def contact_info(self, member_id: MemberId) -> ContactInfo | None:
        """Return the member's contact details, or None before setup."""
        ...


@runtime_checkable
class ProvenanceStore(Protocol):
    """Which resume went to which company, and why (C10)."""

    async def save(self, provenance: Provenance, jd_text: str) -> Provenance:
        """Store ``provenance`` and the JD snapshot; returns it with ``jd_path`` set."""
        ...

    async def get(self, member_id: MemberId, opportunity_id: OpportunityId) -> Provenance | None:
        """Return the latest provenance of one opportunity."""
        ...


class QuestionKey(StrEnum):
    """Canonical keys of common application questions (BF10, BF11).

    Tier-1 adapters (``snoozehire.adapters.fields.question_key``) emit these for
    recognised labels, and answer providers look answers up by them. Unknown labels
    fall back to a slug of the label text.
    """

    FIRST_NAME = "first_name"
    LAST_NAME = "last_name"
    FULL_NAME = "full_name"
    PREFERRED_NAME = "preferred_name"
    EMAIL = "email"
    PHONE = "phone"
    PHONE_COUNTRY_CODE = "phone_country_code"
    CITY = "city"
    CURRENT_COMPANY = "current_company"
    CURRENT_TITLE = "current_title"
    LINKEDIN_URL = "linkedin_url"
    GITHUB_URL = "github_url"
    PORTFOLIO_URL = "portfolio_url"
    RESUME = "resume"
    COVER_LETTER = "cover_letter"
    NOTICE_PERIOD = "notice_period"
    CURRENT_CTC = "current_ctc"
    EXPECTED_CTC = "expected_ctc"
    SPONSORSHIP = "sponsorship"
    WORK_AUTHORIZATION = "work_authorization"
    RELOCATION = "relocation"
    YEARS_EXPERIENCE = "years_experience"
    HOW_HEARD = "how_heard"
    PREVIOUSLY_EMPLOYED = "previously_employed"
    EEO_GENDER = "eeo_gender"
    EEO_RACE = "eeo_race"
    EEO_VETERAN = "eeo_veteran"
    EEO_DISABILITY = "eeo_disability"
