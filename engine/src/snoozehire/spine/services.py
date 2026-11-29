"""What the spine needs from other modules, as protocols (ADR-0001 design rule 4).

Most come from ``snoozehire.contracts``. The ones below are **not** in the contracts
yet; they are defined here so the spine can be built and tested, and are filed as
contract change requests for the integrator:

* :class:`ProfileSource`: the member's latest :class:`Profile` (contact details for
  rendering, ON3). Implemented by the resume module.
* :class:`ProvenanceStore`: saves and loads :class:`Provenance` and the JD snapshot
  (C10). A file implementation lives in :mod:`snoozehire.spine.provenance`; core may
  replace it with the ADR-0009 Application/ScoreIteration tables.
* :class:`ApplyExecutor`: turns one prepared :class:`ApplyJob` into an
  :class:`ApplyOutcome` (tier 1 adapter, tier 2 model run, or park).
* :class:`SessionFactory`: opens the gated :class:`ApplySession` for a job (browser
  module).
"""

from __future__ import annotations

from collections.abc import Callable
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Protocol, runtime_checkable

from snoozehire.contracts._base import MemberId, OpportunityId, utc_now
from snoozehire.contracts.adapters import ApplyJob, ApplyOutcome, ApplySession
from snoozehire.contracts.config import ConfigProvider
from snoozehire.contracts.connectors import Notifier
from snoozehire.contracts.driver import BrainDriver
from snoozehire.contracts.jobs import JobPosting, OpportunityStore
from snoozehire.contracts.policy import AuditSink, PolicyService
from snoozehire.contracts.resume import FactBankProvider, JdExtractor, Profile, Provenance

from .ats_loop import AtsLoopParts

__all__ = [
    "ApplyExecutor",
    "JobServices",
    "ProfileSource",
    "ProvenanceStore",
    "SessionFactory",
]


@runtime_checkable
class ProfileSource(Protocol):
    """The member's latest profile (ON3, ON11)."""

    async def latest(self, member_id: MemberId) -> Profile | None:
        """Return the newest profile, or None before setup."""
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


@runtime_checkable
class ApplyExecutor(Protocol):
    """Applies to one prepared job and reports what the engine observed (X2, BF2)."""

    def known_portal(self, posting: JobPosting) -> bool:
        """True when a tier-1 adapter handles this posting (15 turns, else 40; T7)."""
        ...

    async def apply(self, job: ApplyJob, *, driver: BrainDriver) -> ApplyOutcome:
        """Fill and (unless dry run) submit through the gate; never raise for parks."""
        ...


@runtime_checkable
class SessionFactory(Protocol):
    """Opens the gated browser session for one job (browser module, ADR-0005)."""

    def open(self, job: ApplyJob) -> AbstractAsyncContextManager[ApplySession]:
        """Return a context manager yielding the session; closing it frees the page."""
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
