"""A site that drops the background (headless) browser opens in the standard, visible
window instead (BrowserSessionFactory, headed_fallback). The browser is never disguised;
the site is remembered, and the browser goes back to the background when idle."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any, ClassVar

import pytest
from playwright.async_api import Error as PlaywrightError

from snoozehire.app import sessions as sessions_module
from snoozehire.app.sessions import BrowserSessionFactory, SessionServices
from snoozehire.browser.session import SessionDeps
from snoozehire.browser.settings import BrowserMode, BrowserSettings
from snoozehire.contracts.adapters import ApplyJob
from snoozehire.contracts.errors import AdapterError, FailureKind, HeadlessRefused
from snoozehire.contracts.jobs import ParkReason
from tests.browser.helpers import make_job
from tests.contracts.fakes import InMemoryOpportunityStore, InMemoryPolicy

REFUSING = "careers.globex.example"


class FakeSession:
    def __init__(self, runtime: FakeRuntime, job: ApplyJob, deps: object) -> None:
        self.runtime = runtime
        self.job = job
        self.deps = deps
        self.closed = False
        self.blank_page_seen = False

    async def goto(self, url: str) -> None:
        if self.runtime.headless and REFUSING in url:
            raise HeadlessRefused(ParkReason.BOT_WALL, "refused the headless browser")
        self.runtime.visited.append(url)

    async def close(self) -> None:
        self.closed = True


class FakeRuntime:
    started: ClassVar[list[FakeRuntime]] = []
    no_display: ClassVar[bool] = False
    open_errors: ClassVar[list[Exception]] = []
    """Raised by the next ``open_session`` calls, in order (any runtime)."""
    start_error: ClassVar[Exception | None] = None

    def __init__(self, settings: BrowserSettings, **kwargs: Any) -> None:
        self.settings = settings
        self.offscreen = kwargs.get("offscreen", False)
        self.visited: list[str] = []
        self.stopped = False
        self.busy = False
        self.gone = False

    def closed(self) -> bool:
        return self.gone

    def mark_closed(self) -> None:
        self.gone = True

    @property
    def headless(self) -> bool:
        return self.settings.headless

    def idle(self) -> bool:
        return not self.busy

    async def start(self) -> None:
        if FakeRuntime.start_error is not None:
            raise FakeRuntime.start_error
        if FakeRuntime.no_display and not self.headless:
            msg = "Missing X server or $DISPLAY"
            raise RuntimeError(msg)
        FakeRuntime.started.append(self)

    async def stop(self) -> None:
        self.stopped = True

    async def open_session(self, job: ApplyJob, deps: object) -> FakeSession:
        if FakeRuntime.open_errors:
            raise FakeRuntime.open_errors.pop(0)
        return FakeSession(self, job, deps)


@pytest.fixture
def factory(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> BrowserSessionFactory:
    FakeRuntime.started = []
    FakeRuntime.no_display = False
    FakeRuntime.open_errors = []
    FakeRuntime.start_error = None
    monkeypatch.setattr(sessions_module, "BrowserRuntime", FakeRuntime)
    settings = BrowserSettings(mode=BrowserMode.EPHEMERAL, headless=True, live=True)
    services = SessionServices(
        policy=InMemoryPolicy(),
        store=InMemoryOpportunityStore(),
        evidence_root=tmp_path / "evidence",
        settings=settings,
        visible_wait_seconds=0,
    )
    return BrowserSessionFactory(services, data_dir=tmp_path)


def _job(tmp_path: Path, host: str, opp: str) -> ApplyJob:
    return make_job(f"https://{host}/apply/1", tmp_path, opportunity_id=opp, allowed_hosts=[host])


async def test_a_refusing_site_opens_in_the_visible_browser(
    factory: BrowserSessionFactory, tmp_path: Path
) -> None:
    async with factory.open(_job(tmp_path, REFUSING, "opp-1")) as session:
        assert isinstance(session, FakeSession)
        assert not session.runtime.headless  # the standard, visible browser
    first, visible = FakeRuntime.started
    assert first.headless
    assert not first.offscreen
    assert visible.offscreen  # out of the way until a check needs the member
    assert first.stopped
    assert visible.visited == [f"https://{REFUSING}/apply/1"]

    # Remembered: the next job there opens visible at once (no headless attempt first).
    async with factory.open(_job(tmp_path, REFUSING, "opp-2")) as again:
        assert isinstance(again, FakeSession)
        assert not again.runtime.headless
    assert len(FakeRuntime.started) == 2

    # Any other site goes back to the background once the browser is idle.
    async with factory.open(_job(tmp_path, "jobs.initech.example", "opp-3")) as other:
        assert isinstance(other, FakeSession)
        assert other.runtime.headless
    assert visible.stopped


async def test_a_busy_browser_is_never_swapped_and_the_job_parks(
    factory: BrowserSessionFactory, tmp_path: Path
) -> None:
    runtime = await factory.runtime("asha")
    assert isinstance(runtime, FakeRuntime)
    runtime.busy = True  # another tab (a LinkedIn read) is in use
    with pytest.raises(HeadlessRefused):
        async with factory.open(_job(tmp_path, REFUSING, "opp-1")):
            pass
    assert FakeRuntime.started == [runtime]
    assert not runtime.stopped


async def test_the_member_can_turn_the_visible_fallback_off(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    FakeRuntime.started = []
    monkeypatch.setattr(sessions_module, "BrowserRuntime", FakeRuntime)
    settings = BrowserSettings(
        mode=BrowserMode.EPHEMERAL, headless=True, live=True, headed_fallback=False
    )
    factory = BrowserSessionFactory(
        SessionServices(
            policy=InMemoryPolicy(),
            store=InMemoryOpportunityStore(),
            evidence_root=tmp_path / "evidence",
            settings=settings,
        ),
        data_dir=tmp_path,
    )
    with pytest.raises(HeadlessRefused):
        async with factory.open(_job(tmp_path, REFUSING, "opp-1")):
            pass
    assert all(r.headless for r in FakeRuntime.started)


async def test_the_visible_window_hands_checks_to_the_member(
    factory: BrowserSessionFactory, tmp_path: Path
) -> None:
    """The session in the visible fallback runs with the visible window's settings, so
    a CAPTCHA there is handed to the member (BF5 handoff), not parked at once."""
    async with factory.open(_job(tmp_path, REFUSING, "opp-1")) as session:
        assert isinstance(session, FakeSession)
        deps = session.deps
        assert isinstance(deps, SessionDeps)
        assert not deps.settings.headless


async def test_no_display_keeps_the_background_browser(
    factory: BrowserSessionFactory, tmp_path: Path
) -> None:
    """A machine with no display: the visible launch fails, the background browser
    comes back and the job parks as before; the member is not switched again."""
    FakeRuntime.no_display = True
    with pytest.raises(HeadlessRefused):
        async with factory.open(_job(tmp_path, REFUSING, "opp-1")):
            pass
    assert all(r.headless for r in FakeRuntime.started)
    assert not factory.prefer_visible(_job(tmp_path, "jobs.initech.example", "opp-2"))


def test_linkedin_is_never_retried_in_a_window(
    factory: BrowserSessionFactory, tmp_path: Path
) -> None:
    linkedin = make_job("https://www.linkedin.com/jobs/view/1/", tmp_path)
    assert not factory.prefer_visible(linkedin)  # S7
    assert factory.prefer_visible(_job(tmp_path, "jobs.initech.example", "opp-9"))


async def test_a_visible_job_waits_for_the_busy_browser_so_the_window_opens(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Seen live: during a night run another job kept the background browser busy, the
    retry ran in the background again and the member was never handed the check. A job
    that needs the window now waits for the browser to be free, then opens visibly."""
    FakeRuntime.started = []
    monkeypatch.setattr(sessions_module, "BrowserRuntime", FakeRuntime)
    monkeypatch.setattr(sessions_module, "_VISIBLE_POLL_S", 0.01)
    factory = BrowserSessionFactory(
        SessionServices(
            policy=InMemoryPolicy(),
            store=InMemoryOpportunityStore(),
            evidence_root=tmp_path / "evidence",
            settings=BrowserSettings(mode=BrowserMode.EPHEMERAL, headless=True, live=True),
            visible_wait_seconds=5,
            visible_sites=lambda member: {REFUSING},  # it showed a check before
        ),
        data_dir=tmp_path,
    )
    background = await factory.runtime("asha")
    assert isinstance(background, FakeRuntime)
    background.busy = True  # another job's tab

    async def free_soon() -> None:
        await asyncio.sleep(0.05)
        background.busy = False

    freeing = asyncio.create_task(free_soon())
    async with factory.open(_job(tmp_path, REFUSING, "opp-1")) as session:
        assert isinstance(session, FakeSession)
        assert not session.runtime.headless  # the window opened after the wait
    await freeing
    assert background.stopped


async def test_a_closed_browser_is_started_again(
    factory: BrowserSessionFactory, tmp_path: Path
) -> None:
    """Seen live: the member closed the browser window and every later job of the run
    failed opening a tab. The next job gets a fresh browser instead."""
    async with factory.open(_job(tmp_path, "jobs.initech.example", "opp-1")):
        pass
    (first,) = FakeRuntime.started
    first.gone = True
    async with factory.open(_job(tmp_path, "jobs.initech.example", "opp-2")) as session:
        assert isinstance(session, FakeSession)
        assert session.runtime is not first
    assert first.stopped
    assert len(FakeRuntime.started) == 2


async def test_a_session_that_ended_on_a_blank_page_is_remembered_for_the_retry(
    factory: BrowserSessionFactory, tmp_path: Path
) -> None:
    """The gated session's own record of a page that stayed blank in the background
    browser reaches the spine (``blank_page_seen``) for tier-1 and tier-2 runs alike,
    once: reading it forgets it."""
    blank = _job(tmp_path, "careers.umbrella.example", "opp-1")
    async with factory.open(blank) as session:
        assert isinstance(session, FakeSession)
        assert session.runtime.headless
        session.blank_page_seen = True
    async with factory.open(_job(tmp_path, "jobs.initech.example", "opp-2")):
        pass
    assert not factory.blank_page_seen(_job(tmp_path, "jobs.initech.example", "opp-2"))
    assert factory.blank_page_seen(blank, forget=False)
    assert factory.blank_page_seen(blank)
    assert not factory.blank_page_seen(blank)
    assert factory.prefer_visible(blank)  # the site opens visibly from now on
    assert factory.needs_visible(blank.member_id, "careers.umbrella.example")


async def test_a_member_who_runs_the_visible_browser_gets_an_ordinary_window(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only the fallback window of a headless member stays out of the way."""
    FakeRuntime.started = []
    monkeypatch.setattr(sessions_module, "BrowserRuntime", FakeRuntime)
    factory = BrowserSessionFactory(
        SessionServices(
            policy=InMemoryPolicy(),
            store=InMemoryOpportunityStore(),
            evidence_root=tmp_path / "evidence",
            settings=BrowserSettings(mode=BrowserMode.EPHEMERAL, headless=False, live=True),
        ),
        data_dir=tmp_path,
    )
    async with factory.open(_job(tmp_path, REFUSING, "opp-1")) as session:
        assert isinstance(session, FakeSession)
    (runtime,) = FakeRuntime.started
    assert not runtime.headless
    assert not runtime.offscreen


GONE = "BrowserContext.new_page: Target page, context or browser has been closed"


async def test_a_browser_gone_without_a_close_event_is_started_again_for_the_same_job(
    factory: BrowserSessionFactory, tmp_path: Path
) -> None:
    """Seen live (20 Dec 2026): Chrome quit, its close event never came, and every later
    job failed opening a tab. The job's tab now opens in a fresh browser."""
    async with factory.open(_job(tmp_path, "jobs.initech.example", "opp-1")):
        pass
    (first,) = FakeRuntime.started
    FakeRuntime.open_errors = [PlaywrightError(GONE)]
    async with factory.open(_job(tmp_path, "jobs.initech.example", "opp-2")) as session:
        assert isinstance(session, FakeSession)
        assert session.runtime is not first
    assert first.stopped
    assert len(FakeRuntime.started) == 2


async def test_a_browser_that_keeps_closing_is_a_retriable_failure(
    factory: BrowserSessionFactory, tmp_path: Path
) -> None:
    FakeRuntime.open_errors = [PlaywrightError(GONE), PlaywrightError(GONE)]
    with pytest.raises(AdapterError) as info:
        async with factory.open(_job(tmp_path, "jobs.initech.example", "opp-1")):
            pass
    assert info.value.kind is FailureKind.RETRIABLE
    assert "kept closing" in info.value.detail


@pytest.mark.parametrize("where", ["start", "tab"])
async def test_a_browser_failure_before_any_page_is_retriable_not_a_crash(
    factory: BrowserSessionFactory, tmp_path: Path, where: str
) -> None:
    """No page call ran, so nothing can have been submitted: the job is retried later
    (BF9) instead of being parked as an unconfirmed submit (seen live, 21 Dec 2026)."""
    timeout = PlaywrightError("BrowserType.launch_persistent_context: Timeout 180000ms exceeded.")
    if where == "start":
        FakeRuntime.start_error = timeout
    else:
        FakeRuntime.open_errors = [timeout]
    with pytest.raises(AdapterError) as info:
        async with factory.open(_job(tmp_path, "jobs.initech.example", "opp-1")):
            pass
    assert info.value.kind is FailureKind.RETRIABLE
    # The failed open is not counted as an open session: the next job is not held back.
    FakeRuntime.start_error = None
    async with factory.open(_job(tmp_path, "jobs.initech.example", "opp-2")) as session:
        assert isinstance(session, FakeSession)
