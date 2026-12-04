"""Configuration schema (G1, G2, A2, A4, A8, LOC1-LOC7, S1, S6, T4, T7, H1, H4, H6, H10,
C5-C7, E6, E7, M1, M3, PV1, PV3, PV6, TM5-TM8).

One persistent config per member (G1). The schema forbids unknown keys and validates on
load so mistakes produce clear errors (G2); changes apply on the next run with no prompt
editing. Defaults are the locked product defaults from ``docs/requirements.md`` §12;
values marked ``[A]`` there are assumptions that can be tuned.

The loader (YAML file -> :class:`SnoozeHireConfig`, page-count suggestion for A2) is
implemented by ``snoozehire.config`` (core).
"""

from __future__ import annotations

import re
from datetime import datetime, time
from enum import StrEnum
from pathlib import Path, PurePosixPath
from typing import Protocol, Self, runtime_checkable
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import EmailStr, Field, field_validator, model_validator

from ._base import ContractModel, MemberId
from .driver import ModelTier
from .jobs import Salary, SourceKind
from .policy import AutonomyAction
from .resume import Level, OutputFormat, ResumeTrack

__all__ = [
    "BUILTIN_RESUME_TEMPLATE",
    "CONFIG_SCHEMA_VERSION",
    "DEFAULT_SOURCE_REQUEST_LIMITS",
    "AtsLoopConfig",
    "AutonomyConfig",
    "CapsConfig",
    "ConfigProvider",
    "ConsoleConfig",
    "EvidenceConfig",
    "LocationConfig",
    "MailConfig",
    "MemberInfo",
    "MemberRole",
    "ModelBudgetConfig",
    "NaukriConfig",
    "NotifyConfig",
    "OutreachConfig",
    "PhoneCodesConfig",
    "PrivacyConfig",
    "RemoteMode",
    "ResumeConfig",
    "RoleFamily",
    "RunMode",
    "RunWindow",
    "ScheduleConfig",
    "ScreeningConfig",
    "SearchConfig",
    "ServerConfig",
    "SheetConfig",
    "SnoozeHireConfig",
    "StorageConfig",
    "UnknownLocationPolicy",
    "source_budget_key",
    "template_format",
]

CONFIG_SCHEMA_VERSION = 1
"""Bump with a migration note whenever the config schema changes (IN4)."""

_CRON = re.compile(r"^\s*\S+(\s+\S+){4}\s*$")
_ISO2 = re.compile(r"^[A-Z]{2}$")


_MAX_SOURCE_REQUESTS = 5000

DEFAULT_SOURCE_REQUEST_LIMITS: dict[str, int] = {
    "ats_greenhouse": 200,
    "ats_lever": 200,
    "ats_ashby": 200,
}
"""Shipped per-source daily request budgets (S1, ``[A]``). Public ATS board APIs are read
once per target company, so they get more than a scraped job board (the default
``source_requests_per_day`` of 12 is two full JobSpy runs of one board)."""


def source_budget_key(source: str) -> str:
    """The normalised source name a per-source budget is keyed by (S1)."""
    return source.strip().lower()


def _check_timezone(name: str) -> str:
    try:
        ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError) as exc:
        msg = f"unknown time zone {name!r}; use an IANA name such as 'Asia/Kolkata'"
        raise ValueError(msg) from exc
    return name


class RemoteMode(StrEnum):
    """Remote-job switch, independent of the city list (LOC4)."""

    IN_COUNTRY = "in_country"
    ANYWHERE = "anywhere"
    NONE = "none"


class UnknownLocationPolicy(StrEnum):
    """What to do when a job's location stays unknown (LOC5)."""

    PARK = "park"
    SKIP = "skip"


class RoleFamily(StrEnum):
    """SDE role families accepted by screening (A4, Q1)."""

    GENERAL = "general"
    BACKEND = "backend"
    FRONTEND = "frontend"
    FULL_STACK = "full_stack"
    MOBILE = "mobile"
    ML = "ml"
    DATA = "data"
    INFRA = "infra"
    SECURITY = "security"
    EMBEDDED = "embedded"


class RunMode(StrEnum):
    """Laptop (plugin, localhost console) or team server (TM1, TM8)."""

    LAPTOP = "laptop"
    SERVER = "server"


class MemberRole(StrEnum):
    """Console roles (TM6): an admin never sees members' secrets or private data."""

    MEMBER = "member"
    ADMIN = "admin"


# --------------------------------------------------------------------------- sections


class SearchConfig(ContractModel):
    """One saved search (A1, A2, BF22)."""

    name: str = Field(min_length=1)
    source: SourceKind = SourceKind.LINKEDIN_SEARCH
    keywords: list[str] = Field(default_factory=list[str])
    locations: list[str] = Field(default_factory=list[str])
    remote: bool | None = None
    recency_days: int = Field(default=7, ge=1, le=90)
    levels: list[Level] = Field(default_factory=list[Level])
    pages: int | None = Field(
        default=None,
        ge=1,
        le=40,
        description="Result pages per run; None uses the suggestion from the caps (A2).",
    )
    companies: list[str] = Field(default_factory=list[str], description="BF22 target companies.")
    easy_apply: bool = Field(
        default=False,
        description="LinkedIn search: only jobs with Easy Apply (LinkedIn's own filter).",
    )
    sites: list[str] = Field(
        default_factory=list[str],
        description=(
            "JobSpy boards for a jobspy search (for example indeed, naukri, glassdoor); "
            "empty uses the country pack's defaults. LinkedIn is never a JobSpy site (S1)."
        ),
    )
    enabled: bool = True

    @model_validator(mode="after")
    def _has_target(self) -> Self:
        # A job-alert search reads the alert emails LinkedIn already filtered: it has no
        # keywords of its own.
        if self.source is SourceKind.JOB_ALERT_EMAIL:
            return self
        if not self.keywords and not self.companies:
            msg = f"search {self.name!r} needs keywords or companies"
            raise ValueError(msg)
        return self


class LocationConfig(ContractModel):
    """Location and language targeting (LOC1-LOC7)."""

    cities: list[str] = Field(
        default_factory=list[str], description="Empty means any location (LOC1)."
    )
    countries: list[str] = Field(default_factory=list[str], description="ISO 3166-1 alpha-2.")
    remote: RemoteMode = RemoteMode.IN_COUNTRY
    unknown_location: UnknownLocationPolicy = UnknownLocationPolicy.PARK
    jd_languages: list[str] = Field(default_factory=lambda: ["en"], min_length=1)
    spoken_languages: list[str] = Field(default_factory=lambda: ["en"])
    extra_aliases: dict[str, list[str]] = Field(
        default_factory=dict[str, list[str]],
        description="Extra city aliases on top of the shipped table (LOC2).",
    )

    @field_validator("countries")
    @classmethod
    def _iso2(cls, value: list[str]) -> list[str]:
        codes = [c.strip().upper() for c in value]
        bad = [c for c in codes if not _ISO2.fullmatch(c)]
        if bad:
            msg = f"countries must be ISO 3166-1 alpha-2 codes, got {bad}"
            raise ValueError(msg)
        return codes


class ScreeningConfig(ContractModel):
    """Job-fit screening rules (A4, BF13-BF15, BF17)."""

    role_families: list[RoleFamily] = Field(default_factory=lambda: list(RoleFamily))
    levels: list[Level] = Field(default_factory=list[Level], description="Empty means any.")
    years_ceiling: float | None = Field(
        default=None, ge=0, description="Skip jobs requiring more years than this (A4)."
    )
    min_stack_match: float = Field(default=0.5, ge=0.0, le=1.0, description="BF15.")
    pay_floor: Salary | None = None
    company_blocklist: list[str] = Field(default_factory=list[str])
    bad_words: list[str] = Field(default_factory=list[str])
    bad_word_exceptions: list[str] = Field(default_factory=list[str])
    title_exclude: list[str] = Field(default_factory=list[str])
    allow_clearance_required: bool = False


class CapsConfig(ContractModel):
    """Daily caps and limits, conservative by default (S1, S6, A8, O5, O7, E2, BF4, R4)."""

    applications_per_day: int = Field(default=25, ge=0, le=200)
    emails_per_day: int = Field(default=25, ge=0, le=200)
    linkedin_actions_per_day: int = Field(default=220, ge=0, le=2000)
    naukri_applications_per_day: int = Field(
        default=15,
        ge=0,
        le=50,
        description="Applications sent inside Naukri a day (Naukri's own limit is 50).",
    )
    naukri_actions_per_day: int = Field(
        default=150,
        ge=0,
        le=1000,
        description="Pages and actions on naukri.com a day, search and apply alike (S1).",
    )
    captcha_cooldown_hours: list[int] = Field(
        default_factory=lambda: [6, 24],
        min_length=0,
        max_length=5,
        description=(
            "How long a site rests after its 1st, 2nd... CAPTCHA or bot check (each 1-168 "
            "hours); after the last, its jobs wait for the member. Never solved by the engine."
        ),
    )
    captcha_strike_window_days: int = Field(
        default=7,
        ge=1,
        le=60,
        description="A site's CAPTCHAs older than this no longer count; its pace returns to normal.",
    )
    naukri_min_seconds_between_applies: int = Field(
        default=240,
        ge=0,
        le=3600,
        description="The least time between two Naukri Apply clicks (fixed, never random).",
    )
    post_scans_per_day: int = Field(default=1, ge=0, le=24)
    posts_per_scan: int = Field(default=100, ge=1, le=1000)
    inbox_checks_per_day: int = Field(default=4, ge=0, le=48)
    account_creations_per_day: int = Field(default=3, ge=0, le=50)
    active_applications_per_company: int = Field(default=2, ge=1, le=50)
    contacts_per_company: int = Field(default=2, ge=1, le=50)
    reapply_cooldown_days: int = Field(default=90, ge=0, le=730)
    follow_up_days: int = Field(default=5, ge=1, le=60)
    ghosted_after_days: int = Field(default=21, ge=1, le=365)
    bounce_pause_rate: float = Field(default=0.05, gt=0.0, le=1.0)
    email_spacing_seconds_min: int = Field(default=45, ge=0)
    email_spacing_seconds_max: int = Field(default=90, ge=0)
    otp_reads_per_form: int = Field(default=2, ge=1, le=2)
    adapter_failures_before_pause: int = Field(default=3, ge=1, le=100)
    source_requests_per_day: int = Field(
        default=12,
        ge=0,
        le=_MAX_SOURCE_REQUESTS,
        description=(
            "[A] Daily requests to each discovery source that is not LinkedIn (each JobSpy "
            "board, each public ATS API) unless source_request_limits names it (S1)."
        ),
    )
    source_request_limits: dict[str, int] = Field(
        default_factory=lambda: dict(DEFAULT_SOURCE_REQUEST_LIMITS),
        description=(
            "Daily request budgets of named sources (jobspy_naukri, ats_greenhouse...), "
            "merged over the shipped defaults (S1)."
        ),
    )

    @field_validator("captcha_cooldown_hours")
    @classmethod
    def _cooldown_hours(cls, value: list[int]) -> list[int]:
        if any(not 1 <= hours <= 168 for hours in value):
            msg = "captcha_cooldown_hours must each be 1-168 hours"
            raise ValueError(msg)
        return value

    @field_validator("source_request_limits")
    @classmethod
    def _source_limits(cls, value: dict[str, int]) -> dict[str, int]:
        merged = dict(DEFAULT_SOURCE_REQUEST_LIMITS)
        for raw, limit in value.items():
            name = source_budget_key(raw)
            if not name:
                msg = "source_request_limits keys must be source names such as jobspy_naukri"
                raise ValueError(msg)
            if not 0 <= limit <= _MAX_SOURCE_REQUESTS:
                msg = f"source_request_limits[{name!r}] must be 0-{_MAX_SOURCE_REQUESTS}"
                raise ValueError(msg)
            merged[name] = limit
        return merged

    @model_validator(mode="after")
    def _spacing(self) -> Self:
        if self.email_spacing_seconds_min > self.email_spacing_seconds_max:
            msg = "email_spacing_seconds_min must not exceed email_spacing_seconds_max"
            raise ValueError(msg)
        return self

    def source_request_limit(self, source: str | None) -> int:
        """The daily request budget of one discovery source (S1); None gives the
        default every unnamed source gets."""
        name = source_budget_key(source or "")
        return self.source_request_limits.get(name, self.source_requests_per_day)


class ModelBudgetConfig(ContractModel):
    """Per-application model budget and per-run budget stop (T4, T5, T7)."""

    max_turns_known_portal: int = Field(default=15, ge=1, le=200)
    max_turns_unknown_portal: int = Field(default=40, ge=1, le=400)
    max_input_tokens_per_application: int = Field(default=3_000_000, ge=1)
    max_output_tokens_per_application: int = Field(default=25_000, ge=1)
    max_baseline_context_tokens: int = Field(default=40_000, ge=1)
    max_input_tokens_per_run: int | None = Field(default=None, ge=1, description="T4 stop.")
    model_for_tier: dict[ModelTier, str] = Field(
        default_factory=lambda: {
            ModelTier.CHEAP: "haiku",
            ModelTier.STANDARD: "sonnet",
            ModelTier.STRONG: "opus",
        },
        description="Claude Code model alias per tier (T5).",
    )


class AtsLoopConfig(ContractModel):
    """The tailor/scan loop (C5, C6, C7)."""

    target_score: float = Field(default=90.0, ge=0.0, le=100.0)
    max_iterations: int = Field(default=3, ge=1, le=10)
    early_stop_on_genuine_gaps: bool = True
    evaluator_weight: float = Field(
        default=0.3,
        ge=0.0,
        le=1.0,
        description="[A] Share of the LLM rubric in the combined score; the rest is the "
        "deterministic ATS score (C4).",
    )


BUILTIN_RESUME_TEMPLATE = "builtin-ats"
"""The built-in ATS-friendly resume template (C11), for PDF and DOCX."""

_TEMPLATE_FORMATS: dict[str, OutputFormat] = {
    ".docx": OutputFormat.DOCX,
    ".tex": OutputFormat.PDF,
}


def template_format(template: str) -> OutputFormat | None:
    """The only output format ``template`` can render (a ``.docx`` template renders DOCX,
    a ``.tex`` one PDF), or None for the built-in template, which renders both (C11)."""
    if template == BUILTIN_RESUME_TEMPLATE:
        return None
    return _TEMPLATE_FORMATS.get(PurePosixPath(template).suffix.lower())


class ResumeConfig(ContractModel):
    """Resume tracks, output format and template (ON5, C2, C11)."""

    tracks: list[ResumeTrack] = Field(
        default_factory=list[ResumeTrack],
        description="Resume tracks such as backend or AI, each with include and exclude "
        "keywords and preferred facts. Each JD gets the best-matching track (C2); with "
        "none, the whole fact bank is used in JD-relevance order (ON5).",
    )
    output_format: OutputFormat = Field(
        default=OutputFormat.PDF,
        description="pdf (default) or docx. A portal that takes only DOCX gets DOCX "
        "whatever this says (C11).",
    )
    template: str = Field(
        default=BUILTIN_RESUME_TEMPLATE,
        description="builtin-ats, or the file name of your own .docx (DOCX output) or "
        ".tex (PDF output) template in your templates folder, "
        "<data>/members/<you>/templates/ (C11).",
    )

    @field_validator("template")
    @classmethod
    def _template(cls, value: str) -> str:
        name = value.strip()
        if name == BUILTIN_RESUME_TEMPLATE:
            return name
        path = PurePosixPath(name.replace("\\", "/"))
        if not name or path.is_absolute() or ".." in path.parts or ":" in name:
            msg = (
                f"template must be {BUILTIN_RESUME_TEMPLATE!r} or a file name inside your "
                "templates folder (no absolute path, no '..')"
            )
            raise ValueError(msg)
        if template_format(name) is None:
            msg = "a resume template must be a .docx or a .tex file"
            raise ValueError(msg)
        return name

    @model_validator(mode="after")
    def _consistent(self) -> Self:
        ids = [t.id for t in self.tracks]
        dupes = sorted({i for i in ids if ids.count(i) > 1})
        if dupes:
            msg = f"resume track ids must be unique, duplicated: {dupes}"
            raise ValueError(msg)
        if sum(1 for t in self.tracks if t.default) > 1:
            msg = "at most one resume track can be the default"
            raise ValueError(msg)
        fixed = template_format(self.template)
        if fixed is not None and fixed is not self.output_format:
            msg = (
                f"the template {self.template!r} renders {fixed.value}; set output_format "
                f"to {fixed.value} or use {BUILTIN_RESUME_TEMPLATE!r}"
            )
            raise ValueError(msg)
        return self


class RunWindow(ContractModel):
    """The active window, e.g. overnight, in the member's time zone (H10, S1)."""

    start: time
    end: time
    timezone: str = "UTC"
    days: list[int] = Field(
        default_factory=lambda: [0, 1, 2, 3, 4, 5, 6],
        description="Weekdays (Monday=0) on which a window starts.",
    )
    keep_awake: bool = True

    @field_validator("start", "end", mode="before")
    @classmethod
    def _quoted_time(cls, value: object) -> object:
        if isinstance(value, int | float) and not isinstance(value, bool):
            msg = "write times as quoted 'HH:MM' strings (unquoted 22:00 is a number in YAML)"
            raise ValueError(msg)
        return value

    @field_validator("timezone")
    @classmethod
    def _tz(cls, value: str) -> str:
        return _check_timezone(value)

    @field_validator("days")
    @classmethod
    def _days(cls, value: list[int]) -> list[int]:
        if not value or any(d < 0 or d > 6 for d in value):
            msg = "days must be a non-empty list of weekday numbers 0 (Monday) to 6 (Sunday)"
            raise ValueError(msg)
        return sorted(set(value))

    def contains(self, moment: datetime) -> bool:
        """True when the aware datetime ``moment`` falls inside the window. A window whose
        end is before its start runs past midnight and belongs to its start day."""
        if moment.tzinfo is None:
            msg = "moment must be timezone-aware"
            raise ValueError(msg)
        local = moment.astimezone(ZoneInfo(self.timezone))
        now = local.time().replace(tzinfo=None)
        weekday = local.weekday()
        if self.start == self.end:
            return weekday in self.days
        if self.start < self.end:
            return weekday in self.days and self.start <= now < self.end
        if now >= self.start:
            return weekday in self.days
        if now < self.end:
            return (weekday - 1) % 7 in self.days
        return False


class ScheduleConfig(ContractModel):
    """Cron schedules per module, evaluated in the member's time zone (H1)."""

    apply: str = "0 23 * * *"
    discovery: str = "30 22 * * *"
    fresh_jobs: str = Field(
        default="*/30 8-21 * * *",
        description="The light search for jobs posted in the last few hours (first page of "
        "each LinkedIn/Naukri search, plus job-alert emails); eligible jobs are applied to "
        "right away, newest first.",
    )
    collector: str = "0 22 * * *"
    mail_monitor: str = "*/45 * * * *"
    linkedin_inbox: str = "0 9,13,18,22 * * *"
    follow_ups: str = "0 10 * * *"
    human_todo: str = Field(
        default="0 8 * * *",
        description="The daily 5-minute to-do: one notification listing what only the "
        "member can do (CAPTCHAs, sign-ins, unconfirmed submits, sites to approve); none "
        "when the list is empty. Sent outside the run window too.",
    )

    @field_validator("*")
    @classmethod
    def _cron(cls, value: str) -> str:
        if not _CRON.fullmatch(value):
            msg = f"{value!r} is not a 5-field cron expression"
            raise ValueError(msg)
        return value.strip()


class AutonomyConfig(ContractModel):
    """Per-action autonomy switches (H6). Fully automatic after setup (Q3), portal sign-in
    and account creation included (B3, B5; changed 30 November 2026 by the owner): each
    switch can be turned off. Caps always apply (``caps.account_creations_per_day``)."""

    submit: bool = True
    otp: bool = True
    account_creation: bool = True
    portal_sign_in: bool = True
    outreach_send: bool = True
    allow_employer_domains: bool = Field(
        default=False,
        description=(
            "Opt-in. When an employer's apply flow moves to another domain with the same "
            "name (example.jobs -> example.dev), allow it for that employer without asking, "
            "notify the member and list it on the settings page to remove. Shared sign-in "
            "services and job platforms always wait for the member (ADR-0005)."
        ),
    )

    def allows(self, action: AutonomyAction) -> bool:
        """Return the switch for ``action``."""
        switches = {
            AutonomyAction.SUBMIT: self.submit,
            AutonomyAction.OTP: self.otp,
            AutonomyAction.ACCOUNT_CREATION: self.account_creation,
            AutonomyAction.PORTAL_SIGN_IN: self.portal_sign_in,
            AutonomyAction.OUTREACH_SEND: self.outreach_send,
        }
        return switches[action]


class PhoneCodesConfig(ContractModel):
    """Codes a site texts to the member's phone (B4). Off until the member turns a
    reader on; texts are read on this machine only and never shown to a model."""

    mac_messages: bool = Field(
        default=False,
        description=(
            "Read texts an iPhone forwards to this Mac's Messages app (needs Text Message "
            "Forwarding on the iPhone and Full Disk Access for the app running SnoozeHire)."
        ),
    )
    messages_db: str | None = Field(
        default=None, description="Path of the Messages database; None = the user's own."
    )
    forwarded_from: EmailStr | None = Field(
        default=None,
        description="The address an Android forwarder app mails texts from (to the mailbox).",
    )
    forwarded_subject: str | None = Field(
        default=None,
        min_length=2,
        max_length=60,
        description="A word every forwarded text's subject carries, for example [SMS].",
    )

    @model_validator(mode="after")
    def _subject_with_forwarding(self) -> Self:
        if self.forwarded_from is not None and not (self.forwarded_subject or "").strip():
            msg = "phone_codes.forwarded_subject is required with forwarded_from"
            raise ValueError(msg)
        return self

    @property
    def enabled(self) -> bool:
        """True when any reader is on."""
        return self.mac_messages or self.forwarded_from is not None


class MailConfig(ContractModel):
    """Gmail over IMAP/SMTP with an app password (M1, M3, ADR-0006)."""

    enabled: bool = False
    address: EmailStr | None = None
    imap_host: str = "imap.gmail.com"
    imap_port: int = Field(default=993, ge=1, le=65535)
    smtp_host: str = "smtp.gmail.com"
    smtp_port: int = Field(default=465, ge=1, le=65535)
    app_password_secret: str = Field(
        default="mail/app_password", description="Vault secret name, never the password."
    )
    sender_address: EmailStr | None = Field(
        default=None, description="Optional separate sender mailbox (M3)."
    )
    sender_app_password_secret: str | None = Field(
        default=None,
        description=(
            "Vault secret name of the separate sender mailbox's app password (M3). Unset "
            "means ``sender_address`` is a Gmail send-as alias of ``address``."
        ),
    )

    @model_validator(mode="after")
    def _address_when_enabled(self) -> Self:
        if self.enabled and self.address is None:
            msg = "mail.address is required when mail is enabled"
            raise ValueError(msg)
        return self


class OutreachConfig(ContractModel):
    """Cold outreach to hiring-post authors who ask for email (O1-O7, S6)."""

    enabled: bool = True
    campaign: str = Field(default="default", min_length=1)
    reacher_url: str | None = Field(
        default=None, description="Self-hosted Reacher endpoint, e.g. http://localhost:8080."
    )
    require_genuineness_check: bool = True
    send_follow_up: bool = True


class NotifyConfig(ContractModel):
    """Notification channels (E6, ADR-0008). The console view is always on."""

    email_digest: bool = True
    digest_hour: int = Field(default=8, ge=0, le=23)
    whatsapp_number: str | None = Field(default=None, pattern=r"^\+[1-9]\d{6,14}$")


class SheetConfig(ContractModel):
    """Optional one-way Google Sheets sync via a service account (E7, ADR-0008)."""

    google_sheet_id: str | None = None
    sync_enabled: bool = False

    @model_validator(mode="after")
    def _id_when_enabled(self) -> Self:
        if self.sync_enabled and not self.google_sheet_id:
            msg = "sheet.google_sheet_id is required when sync is enabled"
            raise ValueError(msg)
        return self


class EvidenceConfig(ContractModel):
    """Evidence retention (PV6, BF3)."""

    keep_confirmation_screenshots: bool = True
    keep_error_screenshots: bool = True
    compress_pages: bool = True
    trace_retention_days: int = Field(default=30, ge=1, le=3650)


class PrivacyConfig(ContractModel):
    """Retention of other people's personal data (PV3)."""

    third_party_retention_days: int = Field(
        default=180,
        ge=1,
        le=3650,
        description=(
            "[A] Recruiter contacts, outreach messages, inbox events and LinkedIn messages "
            "older than this are deleted. Opt-outs (suppressions) are kept for good (O6)."
        ),
    )


class StorageConfig(ContractModel):
    """Where data lives; None picks the per-OS user data directory (ADR-0009)."""

    data_dir: Path | None = None
    database_url: str | None = Field(
        default=None, description="SQLAlchemy URL; None means SQLite in data_dir."
    )


class NaukriConfig(ContractModel):
    """Applying inside Naukri, in the member's own signed-in browser (caps in ``caps``)."""

    enabled: bool = Field(
        default=False,
        description=(
            "Apply to jobs that apply inside Naukri. Off until the member signed in to "
            "Naukri once; while off, such jobs wait in Needs attention. Applying sends at "
            "the Apply click; the recruiter's questions come after it."
        ),
    )


class ConsoleConfig(ContractModel):
    """Web console binding (TM5, ADR-0007). Laptop mode binds to localhost only."""

    mode: RunMode = RunMode.LAPTOP
    host: str = "127.0.0.1"
    port: int = Field(default=8765, ge=1, le=65535)

    @model_validator(mode="after")
    def _laptop_is_local(self) -> Self:
        if self.mode is RunMode.LAPTOP and self.host not in {"127.0.0.1", "localhost", "::1"}:
            msg = "laptop mode must bind the console to localhost (ADR-0007)"
            raise ValueError(msg)
        return self


# --------------------------------------------------------------------------- root


class SnoozeHireConfig(ContractModel):
    """The whole per-member configuration (G1)."""

    schema_version: int = Field(default=CONFIG_SCHEMA_VERSION, ge=1)
    member_id: MemberId = "local"
    timezone: str | None = Field(default=None, description="IANA zone; None = system zone.")
    dry_run: bool = Field(default=False, description="Everything except submit and send (H4).")
    telemetry: bool = Field(default=False, description="Off by default, opt-in only (PV1).")
    searches: list[SearchConfig] = Field(default_factory=list[SearchConfig])
    locations: LocationConfig = Field(default_factory=LocationConfig)
    screening: ScreeningConfig = Field(default_factory=ScreeningConfig)
    caps: CapsConfig = Field(default_factory=CapsConfig)
    budgets: ModelBudgetConfig = Field(default_factory=ModelBudgetConfig)
    ats_loop: AtsLoopConfig = Field(default_factory=AtsLoopConfig)
    resume: ResumeConfig = Field(default_factory=ResumeConfig)
    run_window: RunWindow | None = None
    schedules: ScheduleConfig = Field(default_factory=ScheduleConfig)
    autonomy: AutonomyConfig = Field(default_factory=AutonomyConfig)
    mail: MailConfig = Field(default_factory=MailConfig)
    phone_codes: PhoneCodesConfig = Field(default_factory=PhoneCodesConfig)
    outreach: OutreachConfig = Field(default_factory=OutreachConfig)
    notify: NotifyConfig = Field(default_factory=NotifyConfig)
    sheet: SheetConfig = Field(default_factory=SheetConfig)
    evidence: EvidenceConfig = Field(default_factory=EvidenceConfig)
    privacy: PrivacyConfig = Field(default_factory=PrivacyConfig)
    storage: StorageConfig = Field(default_factory=StorageConfig)
    console: ConsoleConfig = Field(default_factory=ConsoleConfig)
    naukri: NaukriConfig = Field(default_factory=NaukriConfig)

    @field_validator("timezone")
    @classmethod
    def _tz(cls, value: str | None) -> str | None:
        return None if value is None else _check_timezone(value)

    @model_validator(mode="after")
    def _unique_search_names(self) -> Self:
        names = [s.name for s in self.searches]
        dupes = sorted({n for n in names if names.count(n) > 1})
        if dupes:
            msg = f"search names must be unique, duplicated: {dupes}"
            raise ValueError(msg)
        if self.schema_version > CONFIG_SCHEMA_VERSION:
            msg = (
                f"config schema_version {self.schema_version} is newer than this engine "
                f"supports ({CONFIG_SCHEMA_VERSION}); upgrade SnoozeHire"
            )
            raise ValueError(msg)
        forwarded = str(self.phone_codes.forwarded_from or "").lower()
        if forwarded and forwarded == str(self.mail.address or "").lower():
            msg = (
                "phone_codes.forwarded_from must be another address than mail.address: "
                "Gmail does not mark mail you send to yourself as authenticated, so "
                "forwarded texts from it would be skipped; let the forwarder app send "
                "from a separate address"
            )
            raise ValueError(msg)
        return self


class MemberInfo(ContractModel):
    """A team member as the server knows them (TM2, TM6). No secrets here."""

    id: MemberId
    display_name: str = Field(min_length=1)
    role: MemberRole = MemberRole.MEMBER
    active: bool = True
    tailscale_login: str | None = Field(default=None, description="Identity header value (TM5).")


class ServerConfig(ContractModel):
    """Team-server settings (TM1, TM7)."""

    server_concurrency: int = Field(default=3, ge=1, le=32)
    per_member_linkedin_concurrency: int = Field(default=1, ge=1, le=1)
    members: list[MemberInfo] = Field(default_factory=list[MemberInfo])

    @model_validator(mode="after")
    def _unique_members(self) -> Self:
        ids = [m.id for m in self.members]
        if len(ids) != len(set(ids)):
            msg = "member ids must be unique"
            raise ValueError(msg)
        return self


@runtime_checkable
class ConfigProvider(Protocol):
    """Gives each run its member's validated config (G1, G2). Implemented by core."""

    def get(self, member_id: MemberId) -> SnoozeHireConfig:
        """Return the member's config or raise :class:`~snoozehire.contracts.errors.ConfigError`."""
        ...
