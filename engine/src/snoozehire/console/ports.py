"""What the console needs from other modules, beyond the shared contracts.

The contracts cover opportunities, policy, audit, secrets, notifiers and sheet sync. The
console also needs a few things no contract defines yet; they are small protocols here
(listed as contract change requests so the integrator can move them into ``contracts``):

* :class:`MemberDirectory`: team members and their roles (TM2, TM6). Core/server.
* :class:`ConfigStore`: read *and save* a member's config (G1, G2). ``ConfigProvider``
  only reads. Core.
* :class:`RunController`: "run now" and resume-a-parked-job (H8, H9). Spine.
* :class:`ResumeImporter`: resume upload -> fact bank, read by script + AI; the AI's
  facts wait for the member to confirm them (ON1, ON2). Resume.
* :class:`HealthProbe`: connector and server health for the admin page (ON7, TM6).
* :class:`SignInLauncher`: open the local headed browser for LinkedIn sign-in on a
  laptop (ON6, TM4). Browser.
* :class:`PortalAccounts`: the member's per-portal accounts, password in the vault
  (BF4, B5). Core (``snoozehire.vault.accounts.PortalAccountBook``).
* :class:`PortalAuthenticators`: an account's authenticator setup key, in the vault
  (opt-in, B5). The same book.
* :class:`BudgetReader`: the member's budget counters with limits, read-only (T7), for
  the live view's AI turns per job. Policy (``PolicyService.budget_status``).
* :class:`MailCounts`: how many messages of each category the mail monitor stored since
  a moment, for the live view's mailbox (counts only). Core (``inbox_events``).
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Any, Protocol, runtime_checkable

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, SecretStr

from snoozehire.contracts._base import MemberId, OpportunityId, utc_now
from snoozehire.contracts.config import MemberInfo, SnoozeHireConfig
from snoozehire.contracts.connectors import ConnectorHealth, PortalAccount
from snoozehire.contracts.policy import ModuleName
from snoozehire.contracts.resume import ImportFormat
from snoozehire.policy.service import BudgetStatus

__all__ = [
    "BudgetReader",
    "ConfigStore",
    "HealthProbe",
    "MailCounts",
    "MemberDirectory",
    "PortalAccounts",
    "PortalAuthenticators",
    "ProposedFact",
    "ResumeImportSummary",
    "ResumeImporter",
    "RunController",
    "RunRefused",
    "RunReports",
    "SignInLauncher",
    "SiteApprovalBook",
    "WaitingAnswers",
]


@runtime_checkable
class MemberDirectory(Protocol):
    """Team members as the server knows them (TM2, TM6). Holds no secrets."""

    async def list_members(self) -> list[MemberInfo]:
        """Every member, active or not, sorted by ID."""
        ...

    async def get(self, member_id: MemberId) -> MemberInfo | None:
        """One member by ID."""
        ...

    async def by_login(self, login: str) -> MemberInfo | None:
        """The member whose ``tailscale_login`` equals ``login`` (case-insensitive)."""
        ...

    async def save(self, member: MemberInfo) -> MemberInfo:
        """Add or replace a member (admin only)."""
        ...


@runtime_checkable
class ConfigStore(Protocol):
    """Member config persistence (G1). ``save`` receives an already validated config."""

    async def load(self, member_id: MemberId) -> SnoozeHireConfig | None:
        """The member's config, or None before setup."""
        ...

    async def save(self, config: SnoozeHireConfig) -> None:
        """Persist ``config`` for ``config.member_id``; applies on the next run (G1)."""
        ...


class RunRefused(Exception):
    """A run the controller will not start now; ``message`` says why (H7, H8, H10)."""

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


@runtime_checkable
class RunController(Protocol):
    """Starts runs and resumes parked jobs (H8, H9). Implemented by the spine, which
    enforces the kill switch, pauses and run windows again (the console checks first)."""

    async def run_now(self, member_id: MemberId, module: ModuleName | None) -> str:
        """Queue a run of ``module`` (None: every module) now; returns a run ID.
        Raises :class:`RunRefused` when nothing can run now (kill switch, pause, run
        window, no runner)."""
        ...

    async def resume_parked(
        self,
        member_id: MemberId,
        opportunity_id: OpportunityId,
        *,
        step: str | None,
        inputs: Mapping[str, str],
    ) -> None:
        """Continue a resolved job from ``step`` without redoing finished steps (H9).
        ``inputs`` carries what the member supplied, e.g. ``{"answer": "..."}``, with
        the park's ``reason`` and ``detail``. Raises when the job was not handed over."""
        ...


class ProposedFact(BaseModel):
    """A fact the AI read from the resume (ON1), shown to the member. Model output:
    the page shows it as text only."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    id: str = ""
    kind: str
    text: str
    source: str = Field(default="", description="The resume lines it was copied from.")
    reason: str = Field(default="", description="Why it was refused; empty when it may be kept.")


class ResumeImportSummary(BaseModel):
    """What the setup wizard shows after a resume upload (ON1: the member confirms).

    The script's facts are saved at upload (``facts``, ``fact_bank_version``). The AI's
    traceable facts (``ai_facts``) wait for the member to tick the ones to keep; the
    refused ones (``ai_rejected``) are shown with the reason and never saved."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    file_name: str
    format: ImportFormat
    facts: int = Field(default=0, ge=0)
    skills: list[str] = Field(default_factory=list[str])
    fact_bank_version: int | None = Field(default=None, ge=1)
    detail: str = ""
    imported_at: AwareDatetime = Field(default_factory=utc_now)
    ai_ran: bool = False
    ai_note: str = Field(default="", description="Why the AI did not read it, when it did not.")
    ai_facts: list[ProposedFact] = Field(default_factory=list[ProposedFact])
    ai_rejected: list[ProposedFact] = Field(default_factory=list[ProposedFact])
    ai_added: int = Field(default=0, ge=0, description="AI facts the member kept and saved.")


@runtime_checkable
class ResumeImporter(Protocol):
    """Resume upload -> fact bank, read by script + AI (ON1, ON2). Implemented on the
    engine (:class:`snoozehire.app.console.EngineResumeImporter`)."""

    async def import_resume(
        self, member_id: MemberId, file_name: str, content: bytes, fmt: ImportFormat
    ) -> ResumeImportSummary:
        """Import ``content``: save the script's facts, then let the AI read it and hold
        its facts for :meth:`confirm_ai`. Raise ``ValueError`` with a member-readable
        message when the file cannot be read."""
        ...

    async def read_with_ai(self, member_id: MemberId) -> ResumeImportSummary:
        """Let the AI read the member's latest upload again (for example once the Claude
        token is saved); raise ``LookupError`` when there is no upload to read."""
        ...

    async def confirm_ai(self, member_id: MemberId, keep: Sequence[str]) -> ResumeImportSummary:
        """Save the waiting AI facts whose IDs are in ``keep`` as a new fact-bank version
        and drop the others; raise ``LookupError`` when no AI facts are waiting."""
        ...

    async def latest(self, member_id: MemberId) -> ResumeImportSummary | None:
        """The member's latest import, or None."""
        ...


@runtime_checkable
class HealthProbe(Protocol):
    """Connector health checks (ON7). ``member_id`` None means server-wide checks only;
    results never include secret values (SEC1)."""

    async def check(
        self, member_id: MemberId | None, *, live: bool = True
    ) -> list[ConnectorHealth]:
        """Run the checks and return one result per connector. ``live=False`` runs only
        the local checks (no mailbox login, no model call): what a page shown on every
        click can afford."""
        ...


@runtime_checkable
class RunReports(Protocol):
    """The member's recent run reports (H5, T4): what each run applied to, skipped and
    parked by reason, errors, tokens and the estimate."""

    async def recent_runs(self, member_id: MemberId, *, limit: int = 10) -> list[dict[str, Any]]:
        """Newest first; each has ``module``, ``status``, ``started_at`` and a one-line
        ``text``."""
        ...


@runtime_checkable
class BudgetReader(Protocol):
    """The member's budget counters with their limits, read-only (T7)."""

    async def budget_status(self, member_id: MemberId) -> list[BudgetStatus]:
        """Today's per-day counters and every other counter of the member."""
        ...


@runtime_checkable
class MailCounts(Protocol):
    """Messages the mail monitor stored, counted by category (never a subject or sender)."""

    async def counts_since(self, member_id: MemberId, since: datetime) -> dict[str, int]:
        """``{category: count}`` of the member's messages received at or after ``since``;
        a message with no category counts as ``other``."""
        ...


@runtime_checkable
class SignInLauncher(Protocol):
    """Opens a site's sign-in page in the member's own headed browser (laptop, TM4)."""

    async def open_sign_in(self, member_id: MemberId, site: str) -> str:
        """Open the sign-in view and return a member-readable instruction."""
        ...


@runtime_checkable
class PortalAccounts(Protocol):
    """The member's portal accounts (BF4, B5): host -> login, the password in the vault.
    Nothing here ever returns a password."""

    async def add(
        self,
        member_id: str,
        host: str,
        *,
        password: SecretStr,
        email: str | None = None,
        username: str | None = None,
    ) -> PortalAccount:
        """Store an existing account (replaces the one on the same host). Raises
        ValueError (or a validation error) for a bad host, e-mail or empty password."""
        ...

    async def list(self, member_id: str) -> list[PortalAccount]:
        """The member's accounts, by host."""
        ...

    async def remove(self, member_id: str, host: str) -> bool:
        """Forget the account on ``host`` and delete its password; False when none."""
        ...


@runtime_checkable
class PortalAuthenticators(Protocol):
    """Authenticator setup keys of the member's portal accounts (opt-in, B5): kept in
    the vault, never returned."""

    async def set_authenticator(self, member_id: str, host: str, setup_key: str) -> None:
        """Keep the key for the account on ``host``. Raises ValueError, never quoting
        the key, for an unknown account or a key that does not parse."""
        ...

    async def has_authenticator(self, member_id: str, host: str) -> bool:
        """True when a key is kept for the account on ``host``."""
        ...

    async def remove_authenticator(self, member_id: str, host: str) -> bool:
        """Delete the key of the account on ``host``; False when none."""
        ...


@runtime_checkable
class SiteApprovalBook(Protocol):
    """Sites the member allowed per employer (approve once, ADR-0005)."""

    async def all(self, member_id: str) -> dict[str, list[str]]:
        """Every employer site with its allowed domains."""
        ...

    async def approve(self, member_id: str, site: str, host: str) -> str:
        """Allow ``host`` for ``site``; returns the allowed domain. Raises ValueError for
        a host that may never be allowed."""
        ...

    async def revoke(self, member_id: str, site: str, domain: str) -> bool:
        """Remove one approval; False when it was not there."""
        ...


@runtime_checkable
class WaitingAnswers(Protocol):
    """Questions a site asked after the application went out (Naukri's drawer) that no
    saved answer covered: skipped there, answered here once for the next job (ON8)."""

    async def waiting(self, member_id: str) -> list[tuple[str, str]]:
        """Each waiting question with where it was asked, newest first."""
        ...

    async def answer(self, member_id: str, question: str, answer: str) -> bool:
        """Save ``answer`` to the Q&A bank and drop the question; False when it was not
        waiting (nothing saved)."""
        ...
