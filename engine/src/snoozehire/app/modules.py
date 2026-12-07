"""Every scheduled module on the engine: discovery, the post collector, the mail monitor,
the LinkedIn inbox and outreach (H1; A1, A2, X1, BF16, BF21, BF22, D1-D5, E2-E5, O1-O7).

:meth:`EngineModules.runners` is what :class:`~snoozehire.app.runtime.EngineRuntime`
hands the spine: one :data:`~snoozehire.spine.runtime.ModuleRunner` per schedule except
``apply`` (the spine's own). The spine's ticker checks the kill switch, the module's
pause and the run window before calling one (H7, H10).

* **discovery** (``schedules.discovery``): the member's source registry from their
  enabled saved searches (:func:`~snoozehire.discovery.factory.build_registry`: LinkedIn
  search in their own browser, JobSpy boards, job-alert emails from their mailbox,
  public ATS boards), then :class:`~snoozehire.discovery.runner.DiscoveryRunner`:
  dedup, store and screen (A4, LOC1-LOC7). A source is only built when an enabled
  search needs it, so nothing reaches the network otherwise.
* **collector** (``schedules.collector``): one budgeted scan of hiring posts for the
  member's enabled ``linkedin_post`` searches (:class:`~snoozehire.collector.collector.PostCollector`):
  classify, route (link -> apply, "email me" -> outreach, "DM me" -> park, scam ->
  skipped) and log every post in the durable post log (D4). New apply and outreach
  opportunities are screened like discovered ones, so they reach the apply and
  outreach ticks.
* **mail monitor** (``schedules.mail_monitor``): first the outreach replies
  (:meth:`~snoozehire.app.outreach.EngineOutreach.process_replies`: opt-outs and
  bounces suppressed for good, O6, S6), then the job-mail monitor
  (:class:`~snoozehire.mail.monitor.JobMailMonitor`: acknowledgements, assessments,
  interviews, offers and rejections move the lifecycle and pull out action items with
  deadlines, E2, E3, E5), then applications silent for ``caps.ghosted_after_days`` turn
  ``ghosted`` (E2). Offers, interviews, assessments and "action needed" mail are
  alerted (E6).
* **LinkedIn inbox** (``schedules.linkedin_inbox``):
  :class:`~snoozehire.inbox.reader.LinkedInInboxReader` within the inbox-check and
  LinkedIn budgets (S1), deduplicated by thread across restarts, linking messages to
  opportunities and alerting on recruiter DMs, interviews, assessments and offers (E4).
* **follow-ups** (``schedules.follow_ups``): outreach first emails and the one
  follow-up (:meth:`~snoozehire.app.outreach.EngineOutreach.outreach_tick`).

LinkedIn pages are read in the member's own browser (:class:`~snoozehire.app.linkedin.BrowserPages`),
pinned to the LinkedIn hosts and unreachable for real hosts unless ``browser.live`` is
on; the collector and the inbox skip a tick that could not reach LinkedIn instead of
spending budget on it. Every model step is the tool-less classifier of its module.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncGenerator, Awaitable, Callable, Sequence
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import httpx

from snoozehire.collector.classifier import PostClassifier
from snoozehire.collector.collector import PostCollector, ScanReport, queries_from_config
from snoozehire.collector.linkedin import Pacing, PageSource
from snoozehire.collector.routing import PostRouter
from snoozehire.collector.store import PostRoute, PostStore
from snoozehire.contracts._base import MemberId
from snoozehire.contracts.config import ConfigProvider, SnoozeHireConfig
from snoozehire.contracts.connectors import (
    InboxEvent,
    MailConnector,
    MessageClass,
    Notification,
    NotificationKind,
    Notifier,
    Priority,
)
from snoozehire.contracts.driver import BrainDriver
from snoozehire.contracts.errors import KillSwitchEngaged, ModulePaused
from snoozehire.contracts.jobs import (
    LifecycleEvent,
    LifecycleState,
    Opportunity,
    OpportunityStore,
    SourceKind,
)
from snoozehire.contracts.policy import PolicyService
from snoozehire.contracts.resume import FactBankProvider, ProfileSource
from snoozehire.discovery.factory import build_registry
from snoozehire.discovery.fetch import FetchedPage, PageFetcher
from snoozehire.discovery.pages import build_fresh_queries, fresh_searches
from snoozehire.discovery.registry import SourceRegistry
from snoozehire.discovery.runner import DiscoveryReport, DiscoveryRunner
from snoozehire.discovery.sources.jobspy_boards import JobSpyScraper
from snoozehire.discovery.sources.naukri_search import (
    SEARCH_READY_SELECTOR as NAUKRI_READY_SELECTOR,
)
from snoozehire.inbox.reader import InboxCheckReport, LinkedInInboxReader
from snoozehire.inbox.store import InboxStore
from snoozehire.live import LiveBoard
from snoozehire.mail.classifier import MailClassifier
from snoozehire.mail.lifecycle import mark_ghosted
from snoozehire.mail.monitor import JobMailMonitor, MonitorReport
from snoozehire.screening.history import ApplicationHistory
from snoozehire.screening.screener import Screener
from snoozehire.spine.runtime import ModuleRunner, ScheduledModule
from snoozehire.spine.todo import DailyTodo
from snoozehire.store.audit import SqlAuditSink
from snoozehire.store.db import Database
from snoozehire.store.repositories import InboxRepository

from .linkedin import BrowserPageFetcher, BrowserPages, SitePageFetcher
from .outreach import EngineOutreach
from .sessions import BrowserSessionFactory

__all__ = [
    "MAIL_LOOKBACK",
    "EngineModules",
    "LinkedInPagesFactory",
    "MailTickReport",
    "SqlInboxEvents",
    "SqlMailCounts",
]

_log = logging.getLogger(__name__)

type LinkedInPagesFactory = Callable[[MemberId], PageSource | None]
"""One member's LinkedIn page reader, or None when LinkedIn cannot be reached (the live
switch is off for a real host). The default reads in the member's own browser."""

MAIL_LOOKBACK = timedelta(days=7)
"""How far back the first mail-monitor run of a process reads; later runs start an hour
before the last successful one. Message-IDs are deduplicated, so overlap is harmless."""

_LINKEDIN_SEARCH_KINDS = frozenset({SourceKind.LINKEDIN_SEARCH, SourceKind.JOB_ALERT_EMAIL})
_NAUKRI_HOSTS = ("www.naukri.com", "naukri.com")
"""The hosts Naukri search pages are pinned to."""
_ALERT_KINDS: dict[MessageClass, NotificationKind] = {
    MessageClass.OFFER: NotificationKind.OFFER,
    MessageClass.INTERVIEW: NotificationKind.INTERVIEW,
    MessageClass.ASSESSMENT: NotificationKind.ASSESSMENT,
    MessageClass.ACTION_NEEDED: NotificationKind.ACTION_NEEDED,
}
_SCREEN_ROUTES = frozenset({PostRoute.APPLY, PostRoute.OUTREACH})
_PAGE = 500


class SqlInboxEvents:
    """The job-mail monitor's :class:`~snoozehire.contracts.connectors.InboxEventStore`
    on the core ``inbox_events`` table (E3): deduplicated by external ID on any channel,
    so a reply the outreach processor already stored is not classified again."""

    def __init__(self, db: Database, *, live: LiveBoard | None = None) -> None:
        self._db = db
        self._live = live

    async def seen(self, member_id: MemberId, external_id: str) -> bool:
        """True when an event with ``external_id`` is stored for the member."""
        return await InboxRepository(self._db, member_id).has(external_id)

    async def add(self, event: InboxEvent) -> InboxEvent:
        """Store once (with its action items); a second add returns the first event.
        A new message is shown on the live view by its category only."""
        stored, created = await InboxRepository(self._db, event.member_id).add(event)
        if created and self._live is not None:
            category = stored.classification.value if stored.classification else "other"
            self._live.publish(
                stored.member_id, stored.opportunity_id or "", "mail", category, "new"
            )
        return stored


class SqlMailCounts:
    """The console's :class:`~snoozehire.console.ports.MailCounts` on ``inbox_events``."""

    def __init__(self, db: Database) -> None:
        self._db = db

    async def counts_since(self, member_id: MemberId, since: datetime) -> dict[str, int]:
        """``{category: count}`` of the member's messages received since ``since``."""
        return await InboxRepository(self._db, member_id).counts_since(since)


class MailTickReport:
    """What one mail-monitor tick did (H5)."""

    __slots__ = ("ghosted", "job_mail", "replies")

    def __init__(self) -> None:
        self.replies = 0
        self.job_mail: MonitorReport | None = None
        self.ghosted: list[LifecycleEvent] = []


class EngineModules:
    """The scheduled runs of every module except apply (see the module docstring)."""

    def __init__(
        self,
        *,
        db: Database,
        policy: PolicyService,
        store: OpportunityStore,
        configs: ConfigProvider,
        mail: Callable[[MemberId], MailConnector | None],
        fact_banks: FactBankProvider,
        profiles: ProfileSource,
        driver: BrainDriver,
        outreach: EngineOutreach,
        sessions: BrowserSessionFactory,
        posts: PostStore,
        inbox: InboxStore,
        linkedin_base_url: str,
        linkedin_hosts: Sequence[str],
        notifier: Notifier | None = None,
        clock: Callable[[], datetime],
        sleeper: Callable[[float], Awaitable[None]] = asyncio.sleep,
        linkedin_pages: LinkedInPagesFactory | None = None,
        jobspy_scraper: JobSpyScraper | None = None,
        live: LiveBoard | None = None,
    ) -> None:
        self._db = db
        self._live = live
        self._policy = policy
        self._store = store
        self._configs = configs
        self._mail = mail
        self._fact_banks = fact_banks
        self._profiles = profiles
        self._driver = driver
        self._outreach = outreach
        self._sessions = sessions
        self.posts = posts
        """The durable post log (D4)."""
        self.inbox = inbox
        """The durable LinkedIn thread states and inbox events (E4)."""
        self._base = linkedin_base_url.rstrip("/")
        self._hosts = tuple(linkedin_hosts)
        self._notifier = notifier
        self._clock = clock
        self._sleep = sleeper
        self._pages_for: LinkedInPagesFactory = linkedin_pages or self._browser_pages
        self._jobspy = jobspy_scraper
        self._mail_since: dict[MemberId, datetime] = {}

    # ------------------------------------------------------------------ LinkedIn pages

    def _browser_pages(self, member_id: MemberId) -> PageSource | None:
        """The member's own browser, or None when the LinkedIn base URL is not reachable
        (a real host while ``browser.live`` is off)."""
        pages = BrowserPages(self._sessions, member_id, hosts=self._hosts)
        return pages if pages.reachable(f"{self._base}/") else None

    def _pacing(self) -> Pacing:
        return Pacing(sleeper=self._sleep)

    # ------------------------------------------------------------------ discovery

    async def _screener(self, config: SnoozeHireConfig) -> Screener:
        member_id = config.member_id
        return Screener(
            config,
            profile=await self._profiles.latest(member_id),
            fact_bank=await self._fact_banks.latest(member_id),
        )

    @asynccontextmanager
    async def _registry(self, config: SnoozeHireConfig) -> AsyncGenerator[SourceRegistry]:
        """The member's sources for this run; the HTTP client lives for the run only."""
        member_id = config.member_id
        kinds = {s.source for s in config.searches if s.enabled}
        fetcher: PageFetcher | None = None
        if kinds & _LINKEDIN_SEARCH_KINDS:
            pages = self._pages_for(member_id)
            if pages is not None:
                fetcher = (
                    BrowserPageFetcher(pages)
                    if isinstance(pages, BrowserPages)
                    else _SnapshotFetcher(pages)
                )
        mail = self._mail(member_id) if SourceKind.JOB_ALERT_EMAIL in kinds else None
        naukri: PageFetcher | None = None
        if SourceKind.NAUKRI_SEARCH in kinds:
            # Naukri's result pages, in the member's own signed-in browser (S1).
            pages = BrowserPages(self._sessions, member_id, hosts=_NAUKRI_HOSTS)
            if pages.reachable("https://www.naukri.com/"):
                naukri = SitePageFetcher(pages, ready_selector=NAUKRI_READY_SELECTOR)
        if SourceKind.ATS_BOARD_API not in kinds:
            yield self._build(config, fetcher, mail, None, naukri)
            return
        async with httpx.AsyncClient(timeout=30.0) as client:
            yield self._build(config, fetcher, mail, client, naukri)

    def _build(
        self,
        config: SnoozeHireConfig,
        fetcher: PageFetcher | None,
        mail: MailConnector | None,
        client: httpx.AsyncClient | None,
        naukri: PageFetcher | None = None,
    ) -> SourceRegistry:
        return build_registry(
            config,
            linkedin_fetcher=fetcher,
            mail=mail,
            http_client=client,
            jobspy_scraper=self._jobspy,
            linkedin_base_url=self._base,
            linkedin_hosts=self._hosts,
            naukri_fetcher=naukri,
            sleep=self._sleep,
        )

    async def run_discovery(
        self, member_id: MemberId, *, fresh: bool = False
    ) -> DiscoveryReport | None:
        """One discovery run (A1, A2, X1); None when the member has no enabled search or
        the kill switch or a pause stopped it before it started.

        ``fresh``: the light, frequent run for jobs posted in the last few hours (the
        first page of each LinkedIn and Naukri search, plus the alert emails), so new
        jobs are applied to within the hour instead of at night."""
        config = self._configs.get(member_id)
        queries = None
        if fresh:
            config = config.model_copy(update={"searches": fresh_searches(config)})
            queries = build_fresh_queries(config)
        if not any(search.enabled for search in config.searches):
            return None
        screener = await self._screener(config)
        async with self._registry(config) as registry:
            live = self._live
            runner = DiscoveryRunner(
                registry=registry,
                store=self._store,
                policy=self._policy,
                screener=screener,
                on_new=(
                    None
                    if live is None
                    else lambda member, opp_id: live.publish(member, opp_id, "found", "job", "new")
                ),
            )
            try:
                report = await runner.run(config, now=self._clock(), queries=queries)
            except (KillSwitchEngaged, ModulePaused) as exc:
                _log.warning("discovery for %s stopped: %s", member_id, exc.message)
                return None
        _log.info(
            "discovery %s: %d found, %d new, %d eligible, %d deferred%s",
            member_id,
            report.found,
            report.new,
            report.eligible,
            report.deferred,
            f" (stopped: {report.stopped})" if report.stopped else "",
        )
        return report

    async def discovery_tick(
        self, member_id: MemberId, scheduled_at: datetime
    ) -> DiscoveryReport | None:
        """The discovery module's scheduled run (``schedules.discovery``)."""
        del scheduled_at
        return await self.run_discovery(member_id)

    async def fresh_tick(
        self, member_id: MemberId, scheduled_at: datetime
    ) -> DiscoveryReport | None:
        """The fresh-jobs run (``schedules.fresh_jobs``): jobs posted in the last hours;
        the spine starts applying right after when it found eligible ones."""
        del scheduled_at
        return await self.run_discovery(member_id, fresh=True)

    # ------------------------------------------------------------------ collector

    async def run_collector(self, member_id: MemberId) -> ScanReport | None:
        """One budgeted post scan (D1-D5); None when the member has no enabled post
        search or LinkedIn cannot be reached."""
        config = self._configs.get(member_id)
        queries = queries_from_config(config)
        if not queries:
            return None
        pages = self._pages_for(member_id)
        if pages is None:
            _log.info("collector for %s skipped: LinkedIn is not reachable", member_id)
            return None
        collector = PostCollector(
            pages=pages,
            policy=self._policy,
            store=self.posts,
            classifier=PostClassifier(self._driver),
            router=PostRouter(self._store),
            pacing=self._pacing(),
            clock=self._clock,
            base_url=self._base,
            allowed_hosts=self._hosts,
        )
        report = await collector.scan(
            member_id, queries=queries, posts_per_scan=config.caps.posts_per_scan
        )
        await self._screen_new(config, report)
        _log.info(
            "collector %s: %s, %d post(s), %d new, routes %s",
            member_id,
            report.status.value,
            report.posts_seen,
            report.posts_new,
            {k.value: v for k, v in report.routes.items()},
        )
        return report

    async def _screen_new(self, config: SnoozeHireConfig, report: ScanReport) -> None:
        """Screen the apply and outreach opportunities this scan created (A4, LOC1-LOC7),
        exactly as discovery screens its own, so they reach the apply and outreach
        ticks. Parked ("DM me") and scam opportunities are left as routed."""
        created = [
            d.opportunity_id
            for d in report.decisions
            if d.created_opportunity and d.opportunity_id and d.route in _SCREEN_ROUTES
        ]
        if not created:
            return
        member_id = config.member_id
        screener = await self._screener(config)
        history = ApplicationHistory.from_opportunities(await self._all(member_id))
        now = self._clock()
        for opportunity_id in created:
            opp = await self._store.get(member_id, opportunity_id)
            if opp is None or opp.state is not LifecycleState.DISCOVERED or opp.is_parked:
                continue
            decision = screener.screen(opp.posting, history=history, now=now, exclude_id=opp.id)
            history.add(await self._store.record_screening(member_id, opp.id, decision))

    async def _all(self, member_id: MemberId) -> list[Opportunity]:
        out: list[Opportunity] = []
        offset = 0
        while True:
            page = await self._store.list_for_member(member_id, limit=_PAGE, offset=offset)
            out.extend(page)
            if len(page) < _PAGE:
                return out
            offset += _PAGE

    async def collector_tick(
        self, member_id: MemberId, scheduled_at: datetime
    ) -> ScanReport | None:
        """The collector's scheduled run (``schedules.collector``)."""
        del scheduled_at
        return await self.run_collector(member_id)

    # ------------------------------------------------------------------ mail monitor

    async def run_mail(self, member_id: MemberId) -> MailTickReport:
        """Outreach replies, then job mail, then ghosted applications (see the module
        docstring). The kill switch or a pause mid-run stops the mail steps; the ghosted
        sweep reads no mail and sends nothing, so it still runs."""
        report = MailTickReport()
        config = self._configs.get(member_id)
        report.replies = len(await self._outreach.process_replies(member_id))
        connector = self._mail(member_id)
        if connector is not None:
            try:
                report.job_mail = await self._job_mail(config, connector)
            except (KillSwitchEngaged, ModulePaused) as exc:
                _log.warning("mail monitor for %s stopped: %s", member_id, exc.message)
        report.ghosted = await mark_ghosted(
            self._store,
            member_id,
            now=self._clock(),
            after_days=config.caps.ghosted_after_days,
        )
        job = report.job_mail
        _log.info(
            "mail monitor %s: %d repl(ies), %d job mail event(s), %d move(s), %d ghosted",
            member_id,
            report.replies,
            len(job.events) if job else 0,
            len(job.transitions) if job else 0,
            len(report.ghosted),
        )
        return report

    async def _job_mail(self, config: SnoozeHireConfig, connector: MailConnector) -> MonitorReport:
        member_id = config.member_id
        started = self._clock()
        since = self._mail_since.get(member_id, started - MAIL_LOOKBACK)
        monitor = JobMailMonitor(
            connector,
            self._store,
            SqlInboxEvents(self._db, live=self._live),
            self._policy,
            MailClassifier(self._driver),
            zone=ZoneInfo(config.timezone or "UTC"),
            audit=SqlAuditSink(self._db),
        )
        report = await monitor.run(member_id, since=since)
        self._mail_since[member_id] = started - timedelta(hours=1)
        zone = ZoneInfo(config.timezone or "UTC")
        for event in report.events:
            await self._alert(event, zone)
        return report

    async def _alert(self, event: InboxEvent, zone: ZoneInfo) -> None:
        """E6: offers, interviews, assessments and "action needed" mail reach the member,
        with who sent it, when, any deadline and the start of the mail."""
        kind = _ALERT_KINDS.get(event.classification) if event.classification else None
        if kind is None or self._notifier is None:
            return
        deadline = next((a.deadline for a in event.action_items if a.deadline), None)
        lines = [
            f"From: {event.sender}",
            f"Received: {event.received_at.astimezone(zone):%a %d %b %Y, %H:%M %Z}",
        ]
        if deadline is not None:
            lines.append(f"Due: {deadline.astimezone(zone):%a %d %b %Y, %H:%M %Z}")
        body = "\n".join(lines)
        if event.snippet:
            body += f"\n\n{event.snippet}"
        await self._notifier.notify(
            Notification(
                member_id=event.member_id,
                kind=kind,
                priority=Priority.HIGH,
                title=f"{kind.value.replace('_', ' ').capitalize()}: {event.subject}"[:200],
                body=body[:4000],
                opportunity_id=event.opportunity_id,
                dedupe_key=f"mail:{event.external_id}",
            )
        )

    async def mail_tick(self, member_id: MemberId, scheduled_at: datetime) -> MailTickReport:
        """The mail monitor's scheduled run (``schedules.mail_monitor``)."""
        del scheduled_at
        return await self.run_mail(member_id)

    # ------------------------------------------------------------------ LinkedIn inbox

    async def run_inbox(self, member_id: MemberId) -> InboxCheckReport | None:
        """One LinkedIn inbox check (E4); None when LinkedIn cannot be reached."""
        pages = self._pages_for(member_id)
        if pages is None:
            _log.info("LinkedIn inbox for %s skipped: LinkedIn is not reachable", member_id)
            return None
        config = self._configs.get(member_id)
        profile = await self._profiles.latest(member_id)
        reader = LinkedInInboxReader(
            pages=pages,
            policy=self._policy,
            store=self.inbox,
            member_name=profile.contact.full_name if profile is not None else member_id,
            opportunities=self._store,
            notifiers=[self._notifier] if self._notifier is not None else [],
            pacing=self._pacing(),
            clock=self._clock,
            timezone=config.timezone or "UTC",
            base_url=self._base,
            allowed_hosts=self._hosts,
        )
        report = await reader.check(member_id)
        _log.info(
            "LinkedIn inbox %s: %s, %d conversation(s), %d opened, %d event(s)",
            member_id,
            report.status.value,
            report.conversations,
            report.threads_opened,
            len(report.events),
        )
        return report

    async def inbox_tick(
        self, member_id: MemberId, scheduled_at: datetime
    ) -> InboxCheckReport | None:
        """The LinkedIn inbox's scheduled run (``schedules.linkedin_inbox``)."""
        del scheduled_at
        return await self.run_inbox(member_id)

    # ------------------------------------------------------------------ schedules (H1)

    def runners(self) -> dict[ScheduledModule, ModuleRunner]:
        """One runner per schedule except ``apply`` (the spine's own tick)."""
        return {
            ScheduledModule.DISCOVERY: self.discovery_tick,
            ScheduledModule.FRESH_JOBS: self.fresh_tick,
            ScheduledModule.COLLECTOR: self.collector_tick,
            ScheduledModule.MAIL_MONITOR: self.mail_tick,
            ScheduledModule.LINKEDIN_INBOX: self.inbox_tick,
            ScheduledModule.FOLLOW_UPS: self._outreach.outreach_tick,
            ScheduledModule.HUMAN_TODO: DailyTodo(
                self._store, self._notifier, clock=self._clock
            ).tick,
        }


class _SnapshotFetcher:
    """A discovery :class:`PageFetcher` over any :class:`PageSource` (test seams)."""

    def __init__(self, pages: PageSource) -> None:
        self._pages = pages

    async def fetch(self, url: str) -> FetchedPage:
        snapshot = await self._pages.fetch(url)
        return FetchedPage(url=snapshot.url, status=snapshot.status, html=snapshot.html)
