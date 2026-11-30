"""A wired :class:`JobServices` with fakes, for workflow and runtime tests."""

from __future__ import annotations

import asyncio
import inspect
from collections import deque
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

from snoozehire.contracts.adapters import ApplyJob, ApplyOutcome, ApplyStatus
from snoozehire.contracts.config import SnoozeHireConfig
from snoozehire.contracts.connectors import Notification, NotifyResult
from snoozehire.contracts.driver import BrainDriver, FakeDriver, StepKind
from snoozehire.contracts.jobs import (
    JobPosting,
    LifecycleState,
    Opportunity,
    ScreeningDecision,
)
from snoozehire.contracts.resume import FactBank, OutputFormat, Profile
from snoozehire.spine.ats_loop import AtsLoopParts
from snoozehire.spine.provenance import FileProvenanceStore
from snoozehire.spine.services import JobServices
from tests.contracts.fakes import InMemoryAuditSink, InMemoryOpportunityStore, InMemoryPolicy
from tests.spine.resume_fakes import (
    DriverJdExtractor,
    DriverTailorer,
    FileRenderer,
    LineChecker,
    ScriptedEvaluator,
    ScriptedScorer,
    StubParseChecker,
    evaluation_result,
    jd_result,
    resume_result,
)

__all__ = [
    "Harness",
    "RecordingNotifier",
    "ScriptedExecutor",
    "StaticConfig",
    "StaticFactBanks",
    "StaticProfiles",
    "submitted",
]


def submitted(url: str = "http://127.0.0.1:8000/confirmation") -> ApplyOutcome:
    """A confirmed submit (BF2)."""
    return ApplyOutcome(status=ApplyStatus.SUBMITTED, reason="confirmed", confirmation_url=url)


class StaticConfig:
    """A :class:`ConfigProvider` with per-member configs."""

    def __init__(self, configs: dict[str, SnoozeHireConfig]) -> None:
        self.configs = configs

    def get(self, member_id: str) -> SnoozeHireConfig:
        return self.configs[member_id]


class StaticFactBanks:
    def __init__(self, banks: dict[str, FactBank]) -> None:
        self.banks = banks

    async def latest(self, member_id: str) -> FactBank | None:
        return self.banks.get(member_id)

    async def get(self, member_id: str, version: int) -> FactBank | None:
        bank = self.banks.get(member_id)
        return bank if bank and bank.version == version else None

    async def save(self, fact_bank: FactBank) -> FactBank:
        self.banks[fact_bank.member_id] = fact_bank
        return fact_bank


class StaticProfiles:
    def __init__(self, profiles: dict[str, Profile]) -> None:
        self.profiles = profiles

    async def latest(self, member_id: str) -> Profile | None:
        return self.profiles.get(member_id)


class ScriptedExecutor:
    """An :class:`ApplyExecutor` returning scripted outcomes and recording jobs."""

    def __init__(
        self,
        outcomes: Iterable[
            ApplyOutcome | Callable[[ApplyJob], ApplyOutcome | Awaitable[ApplyOutcome]]
        ] = (),
        *,
        known: bool = True,
        delay_s: float = 0.0,
        formats: tuple[OutputFormat, ...] | None = None,
    ) -> None:
        self._outcomes = deque(outcomes)
        self.known = known
        self.formats = formats
        """What the scripted portal's upload accepts (C11); None: any format."""
        self.delay_s = delay_s
        self.jobs: list[ApplyJob] = []
        self.running = 0
        self.max_running: dict[str, int] = {}
        self.max_total = 0
        self._active: dict[str, int] = {}

    def queue(
        self, *outcomes: ApplyOutcome | Callable[[ApplyJob], ApplyOutcome | Awaitable[ApplyOutcome]]
    ) -> None:
        self._outcomes.extend(outcomes)

    def known_portal(self, posting: JobPosting) -> bool:
        return self.known

    def resume_formats(self, posting: JobPosting) -> tuple[OutputFormat, ...] | None:
        return self.formats

    async def apply(self, job: ApplyJob, *, driver: BrainDriver) -> ApplyOutcome:
        self.jobs.append(job)
        self.running += 1
        self.max_total = max(self.max_total, self.running)
        key = job.member_id
        self._active[key] = self._active.get(key, 0) + 1
        self.max_running[key] = max(self.max_running.get(key, 0), self._active[key])
        try:
            if self.delay_s:
                await asyncio.sleep(self.delay_s)
            item = self._outcomes.popleft() if self._outcomes else submitted()
            if not callable(item):
                return item
            result = item(job)
            return await result if inspect.isawaitable(result) else result
        finally:
            self.running -= 1
            self._active[key] -= 1


class RecordingNotifier:
    def __init__(self) -> None:
        self.sent: list[Notification] = []

    @property
    def name(self) -> str:
        return "recording"

    async def notify(self, notification: Notification) -> NotifyResult:
        self.sent.append(notification)
        return NotifyResult(channel=self.name, delivered=True)


class FixedClock:
    def __init__(self, now: datetime) -> None:
        self.now = now

    def __call__(self) -> datetime:
        return self.now


@dataclass
class Harness:
    """Fakes wired into :class:`JobServices`; one member, Asha."""

    tmp: Path
    config: SnoozeHireConfig
    fact_bank: FactBank
    profile: Profile
    store: InMemoryOpportunityStore = field(default_factory=InMemoryOpportunityStore)
    policy: InMemoryPolicy = field(default_factory=InMemoryPolicy)
    driver: FakeDriver = field(default_factory=FakeDriver)
    executor: ScriptedExecutor = field(default_factory=ScriptedExecutor)
    notifier: RecordingNotifier = field(default_factory=RecordingNotifier)
    audit: InMemoryAuditSink = field(default_factory=InMemoryAuditSink)
    scorer: ScriptedScorer = field(default_factory=lambda: ScriptedScorer([]))
    tailorer: DriverTailorer = field(default_factory=DriverTailorer)
    renderer: FileRenderer = field(default_factory=FileRenderer)
    clock: FixedClock = field(
        default_factory=lambda: FixedClock(datetime(2026, 11, 30, 18, 0, tzinfo=UTC))
    )
    configs: dict[str, SnoozeHireConfig] = field(default_factory=dict[str, SnoozeHireConfig])

    def __post_init__(self) -> None:
        self.configs.setdefault(self.config.member_id, self.config)
        self.banks = StaticFactBanks({self.fact_bank.member_id: self.fact_bank})
        self.profiles = StaticProfiles({self.profile.member_id: self.profile})
        self.provenance = FileProvenanceStore(self.tmp / "data")

    def services(self) -> JobServices:
        return JobServices(
            store=self.store,
            policy=self.policy,
            config=StaticConfig(self.configs),
            fact_banks=self.banks,
            profiles=self.profiles,
            jd_extractor=DriverJdExtractor(),
            ats=AtsLoopParts(
                tailorer=self.tailorer,
                checker=LineChecker(),
                scorer=self.scorer,
                renderer=self.renderer,
                evaluator=ScriptedEvaluator(),
                parse_checker=StubParseChecker(),
            ),
            apply=self.executor,
            provenance=self.provenance,
            driver=self.driver,
            data_root=self.tmp / "data",
            audit=self.audit,
            notifier=self.notifier,
            clock=self.clock,
        )

    async def eligible(self, posting: JobPosting, member_id: str = "asha") -> Opportunity:
        """Create an opportunity and screen it eligible."""
        created = await self.store.upsert_posting(member_id, posting)
        decision = ScreeningDecision(eligible=True, outcome=LifecycleState.SCREENED_ELIGIBLE)
        return await self.store.record_screening(member_id, created.opportunity.id, decision)

    def script_good_run(self, *, score: float = 92.0) -> None:
        """JD extraction plus one round that reaches the target."""
        self.driver.queue(jd_result(), kind=StepKind.JD_EXTRACT)
        self.driver.queue(resume_result(), kind=StepKind.TAILOR)
        self.driver.queue(evaluation_result(score), kind=StepKind.EVALUATE)
        self.scorer.queue(ScriptedScorer.report(score))

    async def state(self, opportunity_id: str, member_id: str = "asha") -> Opportunity:
        opp = await self.store.get(member_id, opportunity_id)
        assert opp is not None
        return opp
