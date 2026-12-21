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
import contextlib
import logging
from collections.abc import AsyncGenerator, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from dataclasses import dataclass, field, replace
from datetime import datetime
from pathlib import Path
from urllib.parse import urlsplit

from playwright.async_api import Error as PlaywrightError

from snoozehire.browser.evidence import EvidenceStore
from snoozehire.browser.linkedin import LinkedInMeter, is_linkedin_host
from snoozehire.browser.naukri import NaukriMeter
from snoozehire.browser.runtime import BrowserRuntime
from snoozehire.browser.services import (
    AccountLookup,
    AtsGate,
    ProvenanceAtsGate,
    StoreApplyEvents,
)
from snoozehire.browser.session import GatedSession, SessionDeps
from snoozehire.browser.settings import BrowserMode, BrowserSettings
from snoozehire.browser.walls import is_bot_wall_host
from snoozehire.contracts._base import MemberId, utc_now
from snoozehire.contracts.adapters import ApplyJob, ApplySession
from snoozehire.contracts.connectors import MailConnector, Notifier, SecretStore
from snoozehire.contracts.errors import (
    AdapterError,
    Blocked,
    DomainNotAllowed,
    FailureKind,
    HeadlessRefused,
    MemberScopeViolation,
    Parked,
    SnoozeHireError,
)
from snoozehire.contracts.jobs import OpportunityStore, ParkInfo, ParkReason
from snoozehire.contracts.policy import PolicyService
from snoozehire.contracts.tools import JobTokenClaims, ToolContext
from snoozehire.live import LiveBoard
from snoozehire.mail.otp import otp_sender_domains
from snoozehire.mcp.runs import ActiveRuns
from snoozehire.phone.source import TextCodes
from snoozehire.spine.approvals import approvable_domain

__all__ = ["BrowserSessionFactory", "RunSessionProvider", "SessionServices", "off_pin_park"]

_log = logging.getLogger(__name__)

_VISIBLE_POLL_S = 2.0
"""How often a job waiting for the visible window checks whether the browser is free."""

_OPEN_TRIES = 2
"""Tries to open a job's tab: the second on a fresh browser when the first was gone."""

_BROWSER_GONE = "has been closed"
"""Playwright's words for a page, context or browser that went away (TargetClosedError:
"Target page, context or browser has been closed")."""


def _browser_gone(exc: BaseException) -> bool:
    """True when ``exc`` says the browser (or its context) went away."""
    return isinstance(exc, PlaywrightError) and _BROWSER_GONE in str(exc)


def _browser_unavailable(what: str, exc: BaseException) -> AdapterError:
    """A retriable failure for a browser that could not give the job a tab (BF9)."""
    detail = f"{what}: {type(exc).__name__}: {str(exc)[:200]}"
    return AdapterError("browser", FailureKind.RETRIABLE, detail)


def _no_mail(member_id: MemberId) -> MailConnector | None:
    del member_id
    return None


def _no_texts(member_id: MemberId) -> TextCodes | None:
    del member_id
    return None


def off_pin_park(host: str) -> Parked:
    """The park for an apply link that redirects off the job's pinned hosts. A host
    approve-once may allow (the employer's tenant on a hiring platform, a domain of its
    own) parks ``site_not_allowed`` naming it, so the member can allow it with one click
    and the opt-in may allow it on its own (ADR-0005). Seen live: a link to the
    employer's Workday tenant parked as "other" with only "apply by hand". A bot-check
    host is a bot wall (seen live: Radware's ``validate.perfdrive.com`` parked as a site
    to allow), so the cool-down tries the job again later. Any other host keeps that
    park."""
    if is_bot_wall_host(host):
        return Blocked(
            ParkReason.BOT_WALL,
            f"the apply link leads to {host}, a bot check",
            action="apply by hand or retry later",
            step="apply",
        )
    if approvable_domain(host) is not None:
        return Parked(
            ParkReason.SITE_NOT_ALLOWED,
            f"The apply link leads to {host}, a site this job may not open. Allow it only "
            "if it belongs to this employer (for example its hiring platform).",
            action="allow the site for this employer and continue, or apply by hand",
            step="apply",
            host=host,
        )
    return Parked(
        ParkReason.OTHER,
        f"the apply link leads to {host}, outside the job's pinned hosts",
        action="check the apply link and apply by hand",
        step="apply",
    )


def _default_apply_gap(member_id: MemberId) -> float:
    del member_id
    return 240.0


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
    texts: Callable[[MemberId], TextCodes | None] = _no_texts
    """The member's text-message readers for codes sent to the phone (opt-in); None
    disables the ``sms`` channel of ``fill_otp``."""
    live: LiveBoard | None = None
    """The console's live view; each session publishes its actions there."""
    naukri_apply_gap: Callable[[MemberId], float] = _default_apply_gap
    """Each member's least seconds between two Naukri Apply clicks (fixed, S1)."""
    visible_sites: Callable[[MemberId], set[str]] | None = None
    """Sites that showed the member a check before (kept on disk): they open in the
    visible browser from the start, also after a restart."""
    visible_wait_seconds: float = 300.0
    """How long a job that needs the visible window waits for the browser to be free
    (other jobs' tabs close) before it runs in the background browser after all. The
    window is what lets the member solve a check (BF5 handoff)."""


class BrowserSessionFactory:
    """The spine's :class:`~snoozehire.contracts.adapters.SessionFactory`."""

    def __init__(self, services: SessionServices, *, data_dir: Path) -> None:
        self._s = services
        self._data_dir = data_dir
        self._gate = services.ats_gate or ProvenanceAtsGate(services.store)
        self._events = StoreApplyEvents(services.store)
        self._runtimes: dict[MemberId, BrowserRuntime] = {}
        self._meters: dict[MemberId, LinkedInMeter] = {}
        self._naukri_meters: dict[MemberId, NaukriMeter] = {}
        self._cdp_owners: dict[str, MemberId] = {}
        self._lock = asyncio.Lock()
        self._open: dict[MemberId, int] = {}
        """Apply sessions open per member (the browser mode only changes at zero)."""
        self._visible_hosts: dict[MemberId, set[str]] = {}
        """Sites that dropped the member's background browser (opened visible since)."""
        self._no_display: set[MemberId] = set()
        """Members whose visible browser could not start (no display): never switched."""
        self._blank_jobs: set[tuple[MemberId, str]] = set()
        """(member, opportunity) whose session closed on a page that stayed blank in the
        background browser (:attr:`GatedSession.blank_page_seen`)."""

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

    async def _runtime_for(
        self, member_id: MemberId, *, visible: bool, reserve: bool = False
    ) -> BrowserRuntime:
        """The member's runtime, visible when ``visible`` and the member runs headless
        with ``headed_fallback`` (a site that drops headless browsers). The one profile
        allows one browser, so the mode only changes while no session or tab is open;
        otherwise the running browser is used as it is. ``reserve`` counts an apply
        session as open before the lock is released, so no other caller can switch the
        mode under the session being opened (release it with :meth:`_release`).

        A job that wants the visible window while other jobs' tabs keep the background
        browser busy waits for it to be free (``visible_wait_seconds``), so the window
        really opens and the member can be handed a check (seen live: during a night run
        the retry ran in the background browser again and nobody was ever asked)."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + (self._s.visible_wait_seconds if visible else 0.0)
        while True:
            async with self._lock:
                settings = self.browser_settings(member_id)
                switchable = (
                    settings.mode is not BrowserMode.CDP
                    and settings.headless
                    and settings.headed_fallback
                    and member_id not in self._no_display
                )
                want_headless = settings.headless and not (visible and switchable)
                runtime = self._runtimes.get(member_id)
                if runtime is not None and runtime.closed():
                    # Seen live: the visible window was closed and every later job of
                    # the run failed opening a tab. Start a fresh browser instead.
                    _log.warning("the browser was closed; starting it again")
                    with contextlib.suppress(Exception):
                        await runtime.stop()
                    del self._runtimes[member_id]
                    self._open.pop(member_id, None)
                    runtime = None
                mismatch = runtime is not None and switchable and runtime.headless != want_headless
                busy = bool(self._open.get(member_id)) or (
                    runtime is not None and not runtime.idle()
                )
                if not (mismatch and busy and not want_headless and loop.time() < deadline):
                    if runtime is not None and mismatch and not busy:
                        await runtime.stop()
                        del self._runtimes[member_id]
                        runtime = None
                    if runtime is None:
                        self.claim_cdp(member_id, settings)
                        runtime = await self._start(member_id, settings, headless=want_headless)
                        self._runtimes[member_id] = runtime
                    if reserve:
                        self._open[member_id] = self._open.get(member_id, 0) + 1
                    return runtime
            await asyncio.sleep(_VISIBLE_POLL_S)

    async def _start(
        self, member_id: MemberId, settings: BrowserSettings, *, headless: bool
    ) -> BrowserRuntime:
        """Start a runtime in the given mode. A visible fallback that cannot start (no
        display on this machine) falls back to the member's background browser, and the
        member is not switched again: the job then parks as before (BF5)."""
        runtime = BrowserRuntime(
            settings.model_copy(update={"headless": headless}),
            member_id=member_id,
            data_dir=self._data_dir,
            # The fallback window of a headless member stays out of the way until a
            # check needs them (the handoff brings it on screen).
            offscreen=settings.headless and not headless,
        )
        try:
            await runtime.start()
        except Exception:
            if headless or not settings.headless:
                raise
            _log.warning("the visible browser could not start; staying in the background")
            with contextlib.suppress(Exception):
                await runtime.stop()
            self._no_display.add(member_id)
            runtime = BrowserRuntime(settings, member_id=member_id, data_dir=self._data_dir)
            await runtime.start()
        return runtime

    async def release_idle(self, member_id: MemberId) -> bool:
        """Stop the member's browser when nothing uses it (no apply session, no open
        tab), so its profile is free for a sign-in window: Chromium allows one browser
        per profile, and a scheduled module's read leaves the browser running. It
        starts again on next use. False while it is in use; True when stopped or not
        running."""
        async with self._lock:
            runtime = self._runtimes.get(member_id)
            if runtime is None:
                return True
            if self._open.get(member_id) or not runtime.idle():
                return False
            del self._runtimes[member_id]
            await runtime.stop()
            return True

    def _release(self, member_id: MemberId) -> None:
        """One apply session of ``member_id`` closed (see ``reserve``)."""
        self._open[member_id] = max(self._open.get(member_id, 1) - 1, 0)

    def needs_visible(self, member_id: MemberId, host: str) -> bool:
        """True for a site that dropped this member's background browser before, or
        showed them a check (remembered on disk, so also after a restart)."""
        if host in self._visible_hosts.get(member_id, set()):
            return True
        remembered = self._s.visible_sites
        if remembered is None or not host:
            return False
        try:
            return host in remembered(member_id)
        except Exception:  # a read failure only means the background browser first
            _log.warning("could not read the sites that need the visible browser")
            return False

    def prefer_visible(self, job: ApplyJob) -> bool:
        """:class:`~snoozehire.browser.services.VisibleRetry`: open ``job``'s site in the
        visible browser from now on (a bot wall or CAPTCHA met in the background one, or
        a page that stayed blank there).
        False when the member does not run headless, turned the fallback off, runs a
        worker browser (CDP), the site already opens visibly, or the site is LinkedIn
        (S7: a wall there is never retried around, like the handoff)."""
        settings = self.browser_settings(job.member_id)
        host = (urlsplit(job.apply_url).hostname or "").lower()
        if (
            not host
            or is_linkedin_host(host)
            or job.member_id in self._no_display
            or settings.mode is BrowserMode.CDP
            or not settings.headless
            or not settings.headed_fallback
            or self.needs_visible(job.member_id, host)
        ):
            return False
        self._visible_hosts.setdefault(job.member_id, set()).add(host)
        return True

    def blank_page_seen(self, job: ApplyJob, *, forget: bool = True) -> bool:
        """:class:`~snoozehire.browser.services.BlankPages`: True when a session of
        ``job`` closed on a loaded page that stayed blank in the background browser."""
        key = (job.member_id, job.opportunity_id)
        seen = key in self._blank_jobs
        if forget:
            self._blank_jobs.discard(key)
        return seen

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

    def naukri_meter(self, member_id: MemberId) -> NaukriMeter:
        """One shared Naukri action and Apply meter per member (S1)."""
        meter = self._naukri_meters.get(member_id)
        if meter is None:
            meter = NaukriMeter(
                self._s.policy,
                member_id,
                min_interval_seconds=self._s.settings.linkedin_min_interval_seconds,
                min_seconds_between_applies=self._s.naukri_apply_gap(member_id),
            )
            self._naukri_meters[member_id] = meter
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
            naukri=self.naukri_meter(job.member_id),
            otp_sender_domains=tuple(otp_sender_domains(job.portal, host)),
            clock=self._s.clock,
            notify=self._s.notifier.notify if self._s.notifier is not None else None,
            texts=self._s.texts(job.member_id),
            live=(
                self._s.live.for_job(job.member_id, job.opportunity_id)
                if self._s.live is not None
                else None
            ),
        )

    def open(self, job: ApplyJob) -> AbstractAsyncContextManager[ApplySession]:
        """Open a gated session for ``job`` on its apply page; closing it frees the page.

        Tier-1 adapters and tier-2 runs both start on that page (a model run has no
        navigation tool). The first ``goto`` already runs the wall checks, so a bot wall,
        CAPTCHA or sign-in page raises ``Parked`` / ``Blocked`` before any step (BF5)."""
        return self._session(job)

    def _deps_for(self, job: ApplyJob, runtime: BrowserRuntime) -> SessionDeps:
        """:meth:`deps` with the mode the runtime actually runs in: a visible fallback
        window of a headless member hands checks to the member (BF5 handoff) and is
        never taken for the background browser."""
        deps = self.deps(job)
        if deps.settings.headless == runtime.headless:
            return deps
        return replace(
            deps, settings=deps.settings.model_copy(update={"headless": runtime.headless})
        )

    async def _open_reserved(
        self, job: ApplyJob, *, visible: bool
    ) -> tuple[BrowserRuntime, GatedSession]:
        """A runtime in the wanted mode and a session on it, counted as open.

        A browser that is gone though it never said so (its tab fails with "has been
        closed") is marked closed and a fresh one is started for one more try. Any other
        failure before the session exists (the browser would not start, a tab would not
        open) is a retriable :class:`AdapterError`, not a crash: no page call has run, so
        nothing can have been submitted, and the job is retried later instead of being
        parked as an unconfirmed submit (seen live, 21 Dec 2026: 25 jobs whose browser
        had quit were parked for a portal re-check)."""
        member = job.member_id
        for attempt in range(1, _OPEN_TRIES + 1):
            try:
                runtime = await self._runtime_for(member, visible=visible, reserve=True)
            except SnoozeHireError:
                raise
            except Exception as exc:
                raise _browser_unavailable("the browser would not start", exc) from exc
            try:
                session = await runtime.open_session(job, self._deps_for(job, runtime))
            except SnoozeHireError:
                self._release(member)
                raise
            except Exception as exc:
                self._release(member)
                if not _browser_gone(exc):
                    raise _browser_unavailable("the browser would not open a tab", exc) from exc
                runtime.mark_closed()  # the next _runtime_for starts a fresh browser
                if attempt == _OPEN_TRIES:
                    raise _browser_unavailable("the browser kept closing", exc) from exc
                _log.warning("the browser was gone when a tab opened; starting it again")
                continue
            except BaseException:
                self._release(member)
                raise
            return runtime, session
        msg = "unreachable: the loop returns or raises"
        raise AssertionError(msg)

    @asynccontextmanager
    async def _session(self, job: ApplyJob) -> AsyncGenerator[ApplySession]:
        member = job.member_id
        host = (urlsplit(job.apply_url).hostname or "").lower()
        runtime, opened = await self._open_reserved(job, visible=self.needs_visible(member, host))
        session: GatedSession | None = opened
        try:
            try:
                try:
                    await opened.goto(job.apply_url)
                except HeadlessRefused:
                    # The site drops the background browser: open the job again in the
                    # standard, visible window (never a disguised one, BF5) and remember
                    # the site. When the browser is busy, or the member turned this off,
                    # the job parks as before.
                    session = None
                    self._release(member)
                    await opened.close()
                    self._visible_hosts.setdefault(member, set()).add(host)
                    runtime, opened = await self._open_reserved(job, visible=True)
                    session = opened
                    if runtime.headless:
                        raise
                    await opened.goto(job.apply_url)
            except DomainNotAllowed as exc:
                # The apply link redirects off the job's pinned hosts (a shortlink, a
                # redirector): the gate left that page (S3).
                raise off_pin_park(exc.host) from exc
            yield opened
        finally:
            if session is not None:
                if getattr(session, "blank_page_seen", False) is True:
                    self._blank_jobs.add((member, job.opportunity_id))
                self._release(member)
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
