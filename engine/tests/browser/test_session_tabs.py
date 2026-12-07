"""New tabs, tabs that close, late off-pin moves and a platform's maintenance page
(ADR-0005, S3): seen live on careers sites that open the employer's ATS in a new tab."""

from __future__ import annotations

import asyncio

import pytest
from playwright.async_api import Request, Route

from snoozehire.contracts.errors import DomainNotAllowed, Parked
from snoozehire.contracts.jobs import ParkReason
from snoozehire.contracts.tools import ActAction, ActInput, ObserveInput
from tests.browser.conftest import Harness, browser_settings

pytestmark = pytest.mark.slow


def _click(target: str) -> ActInput:
    return ActInput(target=target, action=ActAction.CLICK)


async def test_a_new_tab_that_loads_slowly_is_still_followed(harness: Harness) -> None:
    """Seen live: Apply Now (target=_blank, rel=noopener) opened the employer's ATS in a
    new tab that loaded after the click had settled; the tab was never followed and the
    run reported that the button did nothing."""
    session = await harness.open("pages/new_tab_links.html")

    async def slow(route: Route, request: Request) -> None:
        del request
        await asyncio.sleep(1.5)
        await route.fallback()

    await harness.context.route("**/pages/form.html?tab=1", slow)
    out = await session.act(_click("css=#apply-tab"))
    assert out.ok, out
    assert out.navigated
    assert "form.html" in await session.current_url()


async def test_a_tab_that_closes_itself_returns_to_the_job_page(harness: Harness) -> None:
    """A followed tab that closes (a sign-up window, or the member closing it) leaves the
    run on the page that opened it, never on a closed page every later call fails on."""
    session = await harness.open("pages/new_tab_links.html")
    opened = await session.act(_click("css=#signup-tab"))
    assert opened.navigated
    assert "closing_tab" in await session.current_url()
    out = await session.act(_click("css=#done"))
    assert out.ok, out
    assert "new_tab_links" in await session.current_url()
    snapshot = await session.observe(ObserveInput())
    assert any(n.name == "Apply Now" for n in snapshot.nodes)


async def test_a_closed_job_tab_parks_instead_of_failing(harness: Harness) -> None:
    session = await harness.open("pages/new_tab_links.html")
    await session.page.close()
    with pytest.raises(Parked) as caught:
        await session.observe(ObserveInput())
    assert caught.value.reason is ParkReason.OTHER
    assert "closed" in caught.value.detail


async def test_goto_catches_a_move_off_the_pin_that_lands_late(harness: Harness) -> None:
    """Seen live: a short link's Google Form sent the browser on to a Google sign-in page
    just after goto's own redirect check, so the run sat on about:blank. A page goto
    reads off the pin is refused there too."""
    harness.site.state.redirects["/redir/away"] = "http://localhost:{port}/pages/thanks.html"
    session = await harness.open("pages/job.html", goto=False)
    main_state = session._main_state  # pyright: ignore[reportPrivateUsage]

    async def moved_meanwhile():  # the page moves right after the gate's check
        if "job.html" in session.page.url:
            await session.page.evaluate("location.href = '/redir/away'")
            await session.page.wait_for_url("**/thanks.html")
        return await main_state()

    session._main_state = moved_meanwhile  # pyright: ignore[reportPrivateUsage]
    with pytest.raises(DomainNotAllowed) as caught:
        await session.goto(harness.site.url("pages/job.html"))
    assert caught.value.host == "localhost"
    assert session.page.url == "about:blank"


async def test_a_platform_maintenance_page_parks_as_down_not_as_a_site_to_allow(
    harness: Harness,
) -> None:
    """Seen live: a Workday tenant in its maintenance window sent the browser to
    community.workday.com, and the job asked the member to allow all of workday.com."""
    # goto waits out the navigation the page's own script cut short: keep that short.
    settings = browser_settings(navigation_timeout_ms=1_500)
    session = await harness.open("pages/new_tab_links.html", settings=settings)
    with pytest.raises(Parked) as caught:
        await session.act(_click("css=#apply-down"))
    assert caught.value.reason is ParkReason.OTHER
    assert "maintenance" in caught.value.detail
    assert "community.workday.com" not in session.refused_hosts
    with pytest.raises(Parked):
        await session.goto(harness.site.url("pages/maintenance_redirect.html"))
