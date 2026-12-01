"""Gated browser sessions for apply jobs, and the run lookup browser tools use (ADR-0005,
TM9, BF2, BF4).

* :class:`BrowserSessionFactory` is the spine's :class:`SessionFactory`: one
  :class:`BrowserRuntime` per member (never shared, TM9), one gated page per job, with
  the submit gate, domain pinning, the BF2 backstop, evidence and OTP handling wired to
  the core policy service, the opportunity store and the member's mailbox. Each
  member's runtime gets that member's browser settings (on the team server, the CDP
  endpoint of their own worker), and one CDP endpoint is never attached for two
  members: the second is refused (TM9).
* :class:`RunSessionProvider` is the browser tools' :class:`SessionProvider`: a tool
  call reaches only the session of the run its job token belongs to.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from urllib.parse import urlsplit

from snoozehire.browser.evidence import EvidenceStore
from snoozehire.browser.linkedin import LinkedInMeter
from snoozehire.browser.runtime import BrowserRuntime
from snoozehire.browser.services import (
    AccountLookup,
    AtsGate,
    ProvenanceAtsGate,
    StoreApplyEvents,
)
from snoozehire.browser.session import SessionDeps
from snoozehire.browser.settings import BrowserMode, BrowserSettings
from snoozehire.contracts._base import MemberId, utc_now
from snoozehire.contracts.adapters import ApplyJob, ApplySession
from snoozehire.contracts.connectors import MailConnector, Notifier, SecretStore
from snoozehire.contracts.errors import (
    DomainNotAllowed,
    HeadlessRefused,
    MemberScopeViolation,
    Parked,
)
from snoozehire.contracts.jobs import OpportunityStore, ParkInfo, ParkReason
from snoozehire.contracts.policy import PolicyService
from snoozehire.contracts.tools import JobTokenClaims, ToolContext
from snoozehire.mail.otp import otp_sender_domains
from snoozehire.mcp.runs import ActiveRuns

__all__ = ["BrowserSessionFactory", "RunSessionProvider", "SessionServices"]


def _no_mail(member_id: MemberId) -> MailConnector | None:
    del member_id
    return None


@dataclass(frozen=True, slots=True)
class SessionServices:
    """What every gated session of the engine uses."""

    policy: PolicyService
    store: OpportunityStore
    evidence_root: Path
    settings: BrowserSettings = field(default_factory=BrowserSettings)
    mail: Callable[[MemberId], MailConnector | None] = _no_mail
    """The member's mailbox for OTP codes and links (BF4); None disables ``fill_otp``."""
    secrets: SecretStore | None = None
    accounts: AccountLookup | None = None
    ats_gate: AtsGate | None = None
    """Defaults to :class:`ProvenanceAtsGate` on ``store`` (C10)."""
    clock: Callable[[], datetime] = utc_now
    browser_for: Callable[[MemberId], BrowserSettings] | None = None
    """Each member's browser settings (their worker's CDP endpoint on the team server,
    :class:`~snoozehire.app.workers.WorkerBrowsers`); None: ``settings`` for everyone."""
    notifier: Notifier | None = None
    """Alerts the member (a check to solve in the visible window, the handoff)."""


class BrowserSessionFactory:
    """The spine's :class:`~snoozehire.contracts.adapters.SessionFactory`."""

    def __init__(self, services: SessionServices, *, data_dir: Path) -> None:
        self._s = services
        self._data_dir = data_dir
        self._gate = services.ats_gate or ProvenanceAtsGate(services.store)
        self._events = StoreApplyEvents(services.store)
        self._runtimes: dict[MemberId, BrowserRuntime] = {}
        self._meters: dict[MemberId, LinkedInMeter] = {}
        self._cdp_owners: dict[str, MemberId] = {}
        self._lock = asyncio.Lock()
        self._open: dict[MemberId, int] = {}
        """Apply sessions open per member (the browser mode only changes at zero)."""
        self._visible_hosts: dict[MemberId, set[str]] = {}
        """Sites that dropped the member's background browser (opened visible since)."""

    def browser_settings(self, member_id: MemberId) -> BrowserSettings:
        """The browser settings of one member's runtime (raises when the member has no
        browser on this engine, e.g. no worker on the team server)."""
        resolve = self._s.browser_for
        return resolve(member_id) if resolve is not None else self._s.settings

    def claim_cdp(self, member_id: MemberId, settings: BrowserSettings) -> None:
        """TM9: a CDP endpoint serves one member only. The first member to attach owns
        it for this engine's lifetime; any other member is refused, so member B can
        never act inside member A's signed-in browser."""
        if settings.mode is not BrowserMode.CDP or not settings.cdp_url:
            return
        key = settings.cdp_url.strip().rstrip("/").lower()
        owner = self._cdp_owners.setdefault(key, member_id)
        if owner != member_id:
            msg = "this browser endpoint belongs to another member's worker (TM9)"
            raise MemberScopeViolation(msg)

    async def runtime(self, member_id: MemberId) -> BrowserRuntime:
        """The member's running browser (started on first use), in the member's own mode
        (headless when configured) once nothing else is using a visible one."""
        return await self._runtime_for(member_id, visible=False)

    async def _runtime_for(self, member_id: MemberId, *, visible: bool) -> BrowserRuntime:
        """The member's runtime, visible when ``visible`` and the member runs headless
        with ``headed_fallback`` (a site that drops headless browsers). The one profile
        allows one browser, so the mode only changes while no session or tab is open;
        otherwise the running browser is used as it is."""
        async with self._lock:
            settings = self.browser_settings(member_id)
            switchable = (
                settings.mode is not BrowserMode.CDP
                and settings.headless
                and settings.headed_fallback
            )
            want_headless = settings.headless and not (visible and switchable)
            runtime = self._runtimes.get(member_id)
            if (
                runtime is not None
                and switchable
                and runtime.headless != want_headless
                and not self._open.get(member_id)
                and runtime.idle()
            ):
                await runtime.stop()
                del self._runtimes[member_id]
                runtime = None
            if runtime is None:
                self.claim_cdp(member_id, settings)
                runtime = BrowserRuntime(
                    settings.model_copy(update={"headless": want_headless}),
                    member_id=member_id,
                    data_dir=self._data_dir,
                )
                await runtime.start()
                self._runtimes[member_id] = runtime
            return runtime

    def needs_visible(self, member_id: MemberId, host: str) -> bool:
        """True for a site that dropped this member's background browser before."""
        return host in self._visible_hosts.get(member_id, set())

    def prefer_visible(self, job: ApplyJob) -> bool:
        """:class:`~snoozehire.browser.services.VisibleRetry`: open ``job``'s site in the
        visible browser from now on (a bot wall or CAPTCHA met in the background one).
        False when the member does not run headless, turned the fallback off, runs a
        worker browser (CDP), or the site already opens visibly."""
        settings = self.browser_settings(job.member_id)
        host = (urlsplit(job.apply_url).hostname or "").lower()
        if (
            not host
            or settings.mode is BrowserMode.CDP
            or not settings.headless
            or not settings.headed_fallback
            or self.needs_visible(job.member_id, host)
        ):
            return False
        self._visible_hosts.setdefault(job.member_id, set()).add(host)
        return True

    def meter(self, member_id: MemberId) -> LinkedInMeter:
        """One shared LinkedIn action meter per member (S1)."""
        meter = self._meters.get(member_id)
        if meter is None:
            meter = LinkedInMeter(
                self._s.policy,
                member_id,
                min_interval_seconds=self._s.settings.linkedin_min_interval_seconds,
            )
            self._meters[member_id] = meter
        return meter

    def deps(self, job: ApplyJob) -> SessionDeps:
        """The gate's dependencies for one job."""
        host = urlsplit(job.apply_url).hostname
        return SessionDeps(
            policy=self._s.policy,
            evidence=EvidenceStore(
                self._s.evidence_root, job.member_id, job.opportunity_id, clock=self._s.clock
            ),
            ats_gate=self._gate,
            settings=self.browser_settings(job.member_id),
            events=self._events,
            mail=self._s.mail(job.member_id),
            secrets=self._s.secrets,
            accounts=self._s.accounts,
            linkedin=self.meter(job.member_id),
            otp_sender_domains=tuple(otp_sender_domains(job.portal, host)),
            clock=self._s.clock,
            notify=self._s.notifier.notify if self._s.notifier is not None else None,
        )

    def open(self, job: ApplyJob) -> AbstractAsyncContextManager[ApplySession]:
        """Open a gated session for ``job`` on its apply page; closing it frees the page.

        Tier-1 adapters and tier-2 runs both start on that page (a model run has no
        navigation tool). The first ``goto`` already runs the wall checks, so a bot wall,
        CAPTCHA or sign-in page raises ``Parked`` / ``Blocked`` before any step (BF5)."""
        return self._session(job)

    @asynccontextmanager
    async def _session(self, job: ApplyJob) -> AsyncGenerator[ApplySession]:
        member = job.member_id
        host = (urlsplit(job.apply_url).hostname or "").lower()
        visible = self.needs_visible(member, host)
        runtime = await self._runtime_for(member, visible=visible)
        session = await runtime.open_session(job, self.deps(job))
        self._open[member] = self._open.get(member, 0) + 1
        try:
            try:
                await session.goto(job.apply_url)
            except HeadlessRefused:
                # The site drops the background browser: open the job again in the
                # standard, visible window (never a disguised one, BF5) and remember the
                # site. When the browser is busy, or the member turned this off, the job
                # parks as before.
                await session.close()
                self._open[member] -= 1
                self._visible_hosts.setdefault(member, set()).add(host)
                runtime = await self._runtime_for(member, visible=True)
                session = await runtime.open_session(job, self.deps(job))
                self._open[member] += 1
                if runtime.headless:
                    raise
                await session.goto(job.apply_url)
            except DomainNotAllowed as exc:
                # The apply link redirects off the job's pinned hosts (a shortlink, a
                # redirector): the gate left that page; the member checks the link (S3).
                raise Parked(
                    ParkReason.OTHER,
                    f"the apply link leads to {exc.host}, outside the job's pinned hosts",
                    action="check the apply link and apply by hand",
                    step="apply",
                ) from exc
            yield session
        finally:
            self._open[member] = max(self._open.get(member, 1) - 1, 0)
            await session.close()

    async def close(self) -> None:
        """Stop every member browser this factory started."""
        async with self._lock:
            runtimes = list(self._runtimes.values())
            self._runtimes.clear()
        for runtime in runtimes:
            await runtime.stop()


class RunSessionProvider:
    """The browser tools' session lookup, backed by the spine's :class:`ActiveRuns`."""

    def __init__(self, runs: ActiveRuns) -> None:
        self._runs = runs

    async def session_for(self, claims: JobTokenClaims) -> ApplySession:
        """The gated session of the run ``claims`` belongs to (TM9)."""
        return self._runs.session(ToolContext(claims=claims))

    async def park(self, claims: JobTokenClaims, info: ParkInfo) -> None:
        """Record a park the gated session found (CAPTCHA, wall, account warning) on the
        run; the spine parks the job when the run ends. These are engine findings, so
        they go with the other engine parks, never with the model's ``park_job`` requests
        (whose reasons are restricted, S3)."""
        run = self._runs.get(ToolContext(claims=claims))
        if info not in run.record.engine_parks:
            run.record.engine_parks.append(info)
