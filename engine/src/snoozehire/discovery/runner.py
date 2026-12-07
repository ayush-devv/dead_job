"""One discovery run for one member: sources -> dedup -> store -> screening (Stage 6).

The spine schedules this (H1) and owns retries and recovery; the runner itself is plain
code that is easy to test:

1. stop at once if the kill switch is on or discovery is paused (H7);
2. run every enabled saved search through the sources of its kind (X1), recording each
   source's status so "blocked" never looks like "zero results" (BF16);
3. merge duplicates across sources (X8) and match them to stored opportunities;
4. for a new card without a JD, pre-screen it on the card and open the job page only if
   it might pass (S1, sizing §1); when the LinkedIn budget is spent the card is
   deferred to the next run instead of stored half-known;
5. store the posting, screen it (A4, A8, LOC1-LOC7, BF13-BF17) with ghost/repost
   observations attached (BF20), and record the decision (E2).
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable, Sequence
from datetime import UTC, datetime

from pydantic import BaseModel, ConfigDict, Field

from snoozehire.contracts.adapters import DiscoveryStatus, SearchQuery, SourceContext
from snoozehire.contracts.config import SearchConfig, SnoozeHireConfig
from snoozehire.contracts.errors import (
    AccountHealthWarning,
    AdapterError,
    Blocked,
    KillSwitchEngaged,
    ModulePaused,
)
from snoozehire.contracts.jobs import (
    JobPosting,
    LifecycleState,
    Opportunity,
    OpportunityStore,
    ParkReason,
    ScreenCode,
    ScreeningDecision,
)
from snoozehire.contracts.policy import PolicyService
from snoozehire.screening.history import ApplicationHistory
from snoozehire.screening.screener import Screener

from .dedup import ExistingIndex, align_to, dedupe
from .guard import LinkedInBudgetRefused, ensure_running
from .observations import observe
from .pages import build_queries
from .registry import SourceRegistry

__all__ = ["DiscoveryReport", "DiscoveryRunner", "SourceRun"]

_SCREENING_STEP = "screening"
"""The step of a park the screener made (never one an apply run made)."""


class SourceRun(BaseModel):
    """How one source did for one search (H5 run report)."""

    model_config = ConfigDict(extra="forbid")

    search: str
    source: str
    status: str
    found: int = 0
    actions_used: int = 0
    detail: str = ""


class DiscoveryReport(BaseModel):
    """What one discovery run did (H5)."""

    model_config = ConfigDict(extra="forbid")

    member_id: str
    started_at: datetime
    finished_at: datetime | None = None
    sources: list[SourceRun] = Field(default_factory=list[SourceRun])
    found: int = 0
    unique: int = 0
    new: int = 0
    merged: int = 0
    deferred: int = 0
    eligible: int = 0
    rescreened: int = Field(
        default=0, description="Jobs skipped before, seen again and eligible now (in eligible)."
    )
    skipped: int = 0
    closed: int = 0
    parked: int = 0
    skip_reasons: dict[str, int] = Field(default_factory=dict[str, int])
    linkedin_actions: int = Field(default=0, description="Search-page actions sources charged.")
    jd_pages_opened: int = Field(default=0, description="Job pages opened for cards (charged).")
    stopped: str | None = None
    notes: list[str] = Field(default_factory=list[str])


def _screened_out(opp: Opportunity) -> bool:
    """True for a job the screener itself skipped, which may be screened again. Never a
    job the member skipped (or outreach set aside): that move leaves the screener's
    eligible decision stored, and the member's word stands. Never a scam verdict, which
    may come from a post the screener does not see again."""
    screening = opp.screening
    return (
        opp.state is LifecycleState.SCREENED_SKIPPED
        and not opp.is_parked
        and screening is not None
        and screening.outcome is LifecycleState.SCREENED_SKIPPED
        and all(r.code is not ScreenCode.SCAM for r in screening.reasons)
    )


class DiscoveryRunner:
    """Runs discovery for one member (Stage 6)."""

    def __init__(
        self,
        *,
        registry: SourceRegistry,
        store: OpportunityStore,
        policy: PolicyService,
        screener: Screener,
        page_size: int = 500,
        on_new: Callable[[str, str], None] | None = None,
    ) -> None:
        self._registry = registry
        self._store = store
        self._policy = policy
        self._screener = screener
        self._page_size = page_size
        self._on_new = on_new
        """Told ``(member_id, opportunity_id)`` of each new job that passed screening (the
        console's live view builds a shop for it); it must not raise."""

    async def _existing(self, member_id: str) -> list[Opportunity]:
        """Every stored opportunity of the member (paged; the store defaults to 100)."""
        out: list[Opportunity] = []
        offset = 0
        while True:
            page = await self._store.list_for_member(
                member_id, limit=self._page_size, offset=offset
            )
            out.extend(page)
            if len(page) < self._page_size:
                return out
            offset += self._page_size

    async def run(
        self,
        config: SnoozeHireConfig,
        *,
        now: datetime | None = None,
        queries: Sequence[tuple[SearchConfig, SearchQuery]] | None = None,
    ) -> DiscoveryReport:
        """Run every enabled saved search once and screen what is new.

        Raises :class:`KillSwitchEngaged` (at any point) and :class:`ModulePaused` (when
        paused before the run starts); a pause during the run stops it cleanly.
        """
        moment = now or datetime.now(UTC)
        member = config.member_id
        report = DiscoveryReport(member_id=member, started_at=moment)
        await ensure_running(self._policy, member)
        ctx = SourceContext(
            member_id=member, policy=self._policy, now=moment, dry_run=config.dry_run
        )
        existing = await self._existing(member)
        index = ExistingIndex(existing)
        history = ApplicationHistory.from_opportunities(existing)
        await self._rescreen_parked(existing, ctx, index, history, report)
        collected = await self._discover(queries or build_queries(config), ctx, report)
        batch = dedupe(collected)
        report.found, report.unique = len(collected), len(batch)
        if report.stopped is None:
            await self._ingest(batch, ctx, index, history, report)
        report.finished_at = datetime.now(UTC)
        return report

    async def _discover(
        self,
        queries: Sequence[tuple[SearchConfig, SearchQuery]],
        ctx: SourceContext,
        report: DiscoveryReport,
    ) -> list[JobPosting]:
        collected: list[JobPosting] = []
        for search, query in queries:
            adapters = self._registry.for_kind(search.source)
            if not adapters:
                report.sources.append(
                    SourceRun(
                        search=search.name, source=search.source.value, status="not_configured"
                    )
                )
                continue
            for adapter in adapters:
                try:
                    await ensure_running(self._policy, ctx.member_id)
                    result = await adapter.discover(query, ctx)
                except ModulePaused as exc:
                    report.stopped = f"paused: {exc.message}"
                    return collected
                except KillSwitchEngaged:
                    raise
                except Exception as exc:  # one broken source never takes the run down
                    report.sources.append(
                        SourceRun(
                            search=search.name,
                            source=adapter.name,
                            status=DiscoveryStatus.ERROR.value,
                            detail=f"{type(exc).__name__}: {exc}",
                        )
                    )
                    continue
                report.linkedin_actions += result.actions_used
                report.sources.append(
                    SourceRun(
                        search=search.name,
                        source=adapter.name,
                        status=result.status.value,
                        found=len(result.postings),
                        actions_used=result.actions_used,
                        detail=result.detail,
                    )
                )
                collected.extend(result.postings)
        return collected

    async def _ingest(
        self,
        batch: Sequence[JobPosting],
        ctx: SourceContext,
        index: ExistingIndex,
        history: ApplicationHistory,
        report: DiscoveryReport,
    ) -> None:
        enrich_open = True
        member = ctx.member_id
        for posting in batch:
            try:
                await ensure_running(self._policy, member)
            except ModulePaused as exc:
                report.stopped = f"paused: {exc.message}"
                return
            known = index.find(posting)
            if known is not None:
                result = await self._store.upsert_posting(member, align_to(posting, known))
                report.merged += int(result.merged_sources)
                index.add(result.opportunity)
                opp = result.opportunity
                if _screened_out(opp):
                    enrich_open = await self._rescreen(
                        opp, ctx, index, history, report, enrich_open
                    )
                continue
            if not posting.description:
                verdict = self._screener.prescreen(posting, history=history, now=ctx.now)
                if verdict.keep:
                    read, enrich_open = await self._read_page(posting, ctx, report, enrich_open)
                    if read is None:
                        continue
                    posting = read
            await self._store_and_screen(posting, ctx, index, history, report)

    async def _read_page(
        self, posting: JobPosting, ctx: SourceContext, report: DiscoveryReport, open_: bool
    ) -> tuple[JobPosting | None, bool]:
        """The posting with its job page read (unchanged when its source has no job page;
        None when the page cannot be read now: deferred to a later run), and whether job
        pages may still be opened in this run."""
        enricher = self._registry.enricher_for(posting)
        if enricher is None:
            return posting, open_
        if not open_:
            report.deferred += 1
            return None, open_
        try:
            read = await enricher.enrich(posting, ctx)
        except (LinkedInBudgetRefused, ModulePaused, AccountHealthWarning, Blocked) as exc:
            report.deferred += 1
            report.notes.append(f"stopped opening job pages: {exc}")
            return None, False
        except AdapterError as exc:
            report.deferred += 1
            report.notes.append(str(exc))
            return None, open_
        report.jd_pages_opened += 1
        return read, open_

    async def _rescreen(
        self,
        opp: Opportunity,
        ctx: SourceContext,
        index: ExistingIndex,
        history: ApplicationHistory,
        report: DiscoveryReport,
        open_: bool,
    ) -> bool:
        """Screen a job skipped before again when a search shows it again: a fixed rule or
        a change to the member's settings may let it through now (seen live: "Pune
        Division" was not read as Pune, and 30 jobs a day were skipped). Its job page is
        opened only once its card passes, and nothing is recorded while it stays skipped
        without one. Returns whether job pages may still be opened in this run."""
        posting = opp.posting
        filled: JobPosting | None = None
        if not posting.description:
            if not self._screener.prescreen(posting, history=history, now=ctx.now).keep:
                return open_
            read, open_ = await self._read_page(posting, ctx, report, open_)
            if read is None:
                return open_
            # Screened on the page read (it may say the job is closed), kept on the job.
            posting = filled = read
        decision = self._screener.screen(
            posting,
            history=history,
            observations=observe(posting, now=ctx.now),
            now=ctx.now,
            exclude_id=opp.id,
        )
        if decision.outcome is LifecycleState.SCREENED_SKIPPED and filled is None:
            return open_
        await self._record_again(opp, decision, ctx, index, history, report, filled=filled)
        return open_

    async def _rescreen_parked(
        self,
        existing: Sequence[Opportunity],
        ctx: SourceContext,
        index: ExistingIndex,
        history: ApplicationHistory,
        report: DiscoveryReport,
    ) -> None:
        """Screen the jobs the screener parked as location unknown again, on their stored
        posting (no page is opened): a fixed rule may decide them now (seen live: "Remote"
        with no country and "Maharashtra, India" with no city stayed parked for good, since
        only a job a search shows again was screened again). A job that would park the
        same way is left as it is; any other decision is recorded and the park cleared."""
        for opp in existing:
            park = opp.parked
            if (
                opp.state is not LifecycleState.SCREENED_SKIPPED
                or park is None
                or park.reason is not ParkReason.LOCATION_UNKNOWN
                or park.step != _SCREENING_STEP
            ):
                continue
            decision = self._screener.screen(
                opp.posting,
                history=history,
                observations=observe(opp.posting, now=ctx.now),
                now=ctx.now,
                exclude_id=opp.id,
            )
            if decision.park is not None:
                continue
            await self._store.unpark(
                ctx.member_id, opp.id, resolution=f"screened again: {decision.outcome.value}"
            )
            await self._record_again(opp, decision, ctx, index, history, report)

    async def _record_again(
        self,
        opp: Opportunity,
        decision: ScreeningDecision,
        ctx: SourceContext,
        index: ExistingIndex,
        history: ApplicationHistory,
        report: DiscoveryReport,
        *,
        filled: JobPosting | None = None,
    ) -> None:
        """Record a decision for a job screened again, and count it."""
        opp = await self._store.record_screening(ctx.member_id, opp.id, decision, filled=filled)
        index.add(opp)
        history.add(opp)
        if decision.outcome is LifecycleState.SCREENED_ELIGIBLE:
            report.eligible += 1
            report.rescreened += 1
            if self._on_new is not None:
                self._on_new(ctx.member_id, opp.id)
        elif decision.outcome is LifecycleState.SCREENED_CLOSED:
            report.closed += 1

    async def _store_and_screen(
        self,
        posting: JobPosting,
        ctx: SourceContext,
        index: ExistingIndex,
        history: ApplicationHistory,
        report: DiscoveryReport,
    ) -> None:
        member = ctx.member_id
        result = await self._store.upsert_posting(member, posting)
        opp = result.opportunity
        if not result.created:
            report.merged += int(result.merged_sources)
            index.add(opp)
            return
        report.new += 1
        decision = self._screener.screen(
            posting,
            history=history,
            observations=observe(posting, now=ctx.now),
            now=ctx.now,
            exclude_id=opp.id,
        )
        opp = await self._store.record_screening(member, opp.id, decision)
        index.add(opp)
        history.add(opp)
        if decision.outcome is LifecycleState.SCREENED_ELIGIBLE:
            report.eligible += 1
            if self._on_new is not None:
                self._on_new(member, opp.id)
        elif decision.outcome is LifecycleState.SCREENED_CLOSED:
            report.closed += 1
        else:
            report.skipped += 1
            counts = Counter(report.skip_reasons)
            counts.update(reason.code.value for reason in decision.reasons)
            report.skip_reasons = dict(counts)
        if decision.park is not None:
            report.parked += 1
