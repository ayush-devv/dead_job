"""What the spine needs from other modules, as protocols (ADR-0001 design rule 4).

Most come from ``snoozehire.contracts``. :class:`ProfileSource`, :class:`ProvenanceStore`
(``contracts.resume``) and :class:`SessionFactory` (``contracts.adapters``) were defined
here first and moved into the contracts at integration; they are re-exported so old
imports keep working. :class:`ApplyExecutor` (one prepared :class:`ApplyJob` in, one
:class:`ApplyOutcome` out: tier 1 adapter, tier 2 model run, or park) stays spine-local.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Protocol, runtime_checkable

from pydantic import JsonValue

from snoozehire.browser.posting import PostingCheck
from snoozehire.contracts._base import MemberId, utc_now
from snoozehire.contracts.adapters import ApplyJob, ApplyOutcome, SessionFactory
from snoozehire.contracts.config import ConfigProvider
from snoozehire.contracts.connectors import Notifier
from snoozehire.contracts.driver import BrainDriver
from snoozehire.contracts.jobs import JobPosting, OpportunityStore
from snoozehire.contracts.policy import AuditSink, PolicyService
from snoozehire.contracts.resume import (
    AnswerProvider,
    FactBankProvider,
    JdExtractor,
    OutputFormat,
    ProfileSource,
    ProvenanceStore,
)
from snoozehire.live import LiveBoard

from .approvals import FileSiteApprovals
from .ats_loop import AtsLoopParts
from .attempts import AttemptLedger, FileAttemptLedger
from .cooldown import SiteCooldowns

__all__ = [
    "AdapterHealth",
    "ApplyExecutor",
    "JobServices",
    "PostingChecker",
    "ProfileSource",
    "ProvenanceStore",
    "RunLog",
    "SessionFactory",
]


@runtime_checkable
class PostingChecker(Protocol):
    """BF1: is the posting still open? One plain request, before tailoring and before the
    browser (``browser.posting.HttpPostingChecker``)."""

    async def check(self, posting: JobPosting) -> PostingCheck:
        """``closed``, ``blocked`` (a wall: park, BF5), ``open`` or ``unknown`` (go on)."""
        ...


@runtime_checkable
class ApplyExecutor(Protocol):
    """Applies to one prepared job and reports what the engine observed (X2, BF2)."""

    def known_portal(self, posting: JobPosting) -> bool:
        """True when a tier-1 adapter handles this posting (15 turns, else 40; T7)."""
        ...

    def resume_formats(self, posting: JobPosting) -> tuple[OutputFormat, ...] | None:
        """The resume formats this posting's portal accepts, most preferred first, as
        its adapter declares them; None when any format will do (C11: "DOCX when a
        portal asks for it")."""
        ...

    async def apply(self, job: ApplyJob, *, driver: BrainDriver) -> ApplyOutcome:
        """Fill and (unless dry run) submit through the gate; never raise for parks."""
        ...


@runtime_checkable
class AdapterHealth(Protocol):
    """Counts adapter results for R4 and the H7 auto-pause (core's ``AutoPause``)."""

    async def record_adapter_result(
        self, member_id: MemberId, adapter: str, *, ok: bool, portal: str = "unknown"
    ) -> bool:
        """Record one result of ``adapter``; True when apply was paused because it
        failed too often in a row."""
        ...

    async def degraded_portals(self) -> frozenset[str]:
        """The portals whose jobs are held because their adapter is degraded (R4): an
        apply run tries at most one of each."""
        ...


@runtime_checkable
class RunLog(Protocol):
    """Where scheduled runs and their job outcomes are reported (H5, T4); the store's
    ``SqlRunLog`` implements it. Both writes are idempotent (a replayed step may repeat
    them)."""

    async def open_run(
        self, member_id: MemberId, run_id: str, module: str, *, jobs: int | None = None
    ) -> None:
        """Open a run; ``jobs`` is how many job workflows an apply run started."""
        ...

    async def close_run(
        self, member_id: MemberId, run_id: str, *, status: str, summary: Mapping[str, JsonValue]
    ) -> None:
        """Close a module run with its report."""
        ...

    async def add_job(
        self,
        member_id: MemberId,
        run_id: str,
        opportunity_id: str,
        entry: Mapping[str, JsonValue],
        usage: Mapping[str, JsonValue],
    ) -> None:
        """Record one job workflow's outcome and model usage on its run."""
        ...


@dataclass(frozen=True, slots=True)
class JobServices:
    """Everything the job workflow uses. Built once by the composition root."""

    store: OpportunityStore
    policy: PolicyService
    config: ConfigProvider
    fact_banks: FactBankProvider
    profiles: ProfileSource
    jd_extractor: JdExtractor
    ats: AtsLoopParts
    apply: ApplyExecutor
    provenance: ProvenanceStore
    driver: BrainDriver
    data_root: Path
    """Per-member files go under ``<data_root>/<member>/`` (ADR-0009 §4)."""
    audit: AuditSink | None = None
    notifier: Notifier | None = None
    clock: Callable[[], datetime] = field(default=utc_now)
    attempts: AttemptLedger | None = None
    """Apply markers and retry state (R1, BF2, BF9); defaults to files under
    ``data_root`` (see :meth:`attempt_ledger`)."""
    adapter_health: AdapterHealth | None = None
    """Where each apply outcome is counted for its adapter (R4); repeated failures
    pause apply (H7). None: not counted."""
    posting_check: PostingChecker | None = None
    """The BF1 posting-open check run before tailoring and the browser; None: skipped."""
    run_log: RunLog | None = None
    """Where each scheduled run and each job of it is reported (H5, T4); None: not
    recorded."""

    approvals: FileSiteApprovals | None = None
    """Sites the member allowed per employer (approve once, ADR-0005); defaults to files
    under ``data_root`` (see :meth:`site_approvals`)."""

    live: LiveBoard | None = None
    """The console's live view of each job's steps (in memory); None: not published."""

    answers: Callable[[MemberId], AnswerProvider] | None = None
    """Each member's answers (the same the form filling uses): a job that waited on a
    question they now answer runs again on its own (:mod:`.revive`); None: never."""

    cooldowns: SiteCooldowns | None = None
    """Sites that showed a CAPTCHA or bot check rest, then are retried slower
    (:mod:`.cooldown`); None: CAPTCHA jobs simply wait for the member."""

    def attempt_ledger(self) -> AttemptLedger:
        """The attempt ledger: ``attempts``, or the file ledger under ``data_root``."""
        return self.attempts if self.attempts is not None else FileAttemptLedger(self.data_root)

    def site_approvals(self) -> FileSiteApprovals:
        """The approvals: ``approvals``, or the files under ``data_root``."""
        return self.approvals if self.approvals is not None else FileSiteApprovals(self.data_root)
