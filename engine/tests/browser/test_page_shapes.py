"""Pages the run could not see (faults seen live in December 2026).

* A script-built apply page (Phenom) keeps its body hidden while it loads; a model that
  looked three times in five seconds parked it as blank. Observe now waits, bounded.
* A careers page on one domain showed its job in a frame on the platform's other
  domain; the run saw only a logo, and nothing said why. The frame's host is now kept,
  so the job parks ``site_not_allowed`` for it and approve-once can allow it.
"""

from __future__ import annotations

from typing import cast

import pytest
from playwright.async_api import Frame

from snoozehire.browser.hosts import on_job_platform
from snoozehire.contracts.errors import DomainNotAllowed
from snoozehire.contracts.tools import ObserveInput
from tests.browser.conftest import Harness, browser_settings

pytestmark = pytest.mark.slow


async def test_observe_waits_for_a_page_still_building_itself(harness: Harness) -> None:
    session = await harness.open("pages/slow_render.html")
    nodes = (await session.observe(ObserveInput())).nodes
    assert {"Email", "Next"} <= {n.name for n in nodes}


async def test_observe_of_a_page_that_stays_blank_ends(harness: Harness) -> None:
    settings = browser_settings(render_wait_ms=600)
    session = await harness.open("pages/slow_render.html", settings=settings)
    await session.page.evaluate("() => { document.getElementById('app').remove(); }")
    assert (await session.observe(ObserveInput())).nodes == []


class _Frame:
    """A stand-in child frame: its URL and its parent's."""

    def __init__(self, url: str, parent: _Frame | None) -> None:
        self.url = url
        self.parent_frame = parent


async def test_a_frame_on_the_employers_other_domain_is_offered_for_allowing(
    harness: Harness,
) -> None:
    session = await harness.open(
        "pages/job.html",
        host="careers.examplehire.io",
        goto=False,
        settings=browser_settings(live=True),
    )
    note = session._note_platform_frame  # pyright: ignore[reportPrivateUsage]
    page = _Frame(session.job.apply_url, None)
    note(cast("Frame", _Frame("https://www.googletagmanager.com/ns.html?id=GTM-1", page)))
    assert session.refused_hosts == []
    note(cast("Frame", _Frame("https://acme.examplehire.com/employer/jobs/careers", page)))
    assert session.refused_hosts == ["acme.examplehire.com"]


def test_mynexthire_is_a_hiring_platform() -> None:
    assert on_job_platform("acme.mynexthire.com")
    assert on_job_platform("acme.careers.mynexthire.io")
    assert not on_job_platform("mynexthire.com")


async def test_a_loaded_page_that_stays_blank_in_the_background_is_recorded(
    harness: Harness,
) -> None:
    """Seen live on Phenom career sites in the background browser: the document loads
    (its title is there) but nothing ever shows. The session records that itself, so the
    job can be tried once in the visible window (S3: never the model's word)."""
    session = await harness.open(
        "pages/blank_render.html", settings=browser_settings(render_wait_ms=400)
    )
    assert not session.blank_page_seen
    assert (await session.observe(ObserveInput())).nodes == []
    assert session.blank_page_seen
    # The page draws after all: a later look clears the record ("ended blank").
    await session.page.evaluate(
        "() => { document.getElementById('app').innerHTML ="
        " '<button type=\"button\">Apply</button>';"
        " document.body.style.visibility = 'visible'; }"
    )
    assert (await session.observe(ObserveInput())).nodes
    assert not session.blank_page_seen


async def test_a_page_that_builds_itself_is_not_recorded_blank(harness: Harness) -> None:
    session = await harness.open("pages/slow_render.html")
    assert (await session.observe(ObserveInput())).nodes
    assert not session.blank_page_seen


async def test_a_blank_page_in_the_visible_window_is_not_recorded(harness: Harness) -> None:
    settings = browser_settings(render_wait_ms=400, headless=False)
    session = await harness.open("pages/blank_render.html", settings=settings)
    assert (await session.observe(ObserveInput())).nodes == []
    assert not session.blank_page_seen


async def test_a_page_that_moves_off_the_pin_by_script_is_refused_at_goto(
    harness: Harness,
) -> None:
    """Seen live: forms.gle answered 200 and its script then moved to docs.google.com;
    the gate refused that move after ``goto`` had returned, and the run was left on
    about:blank with no word why. The move now counts as the redirect it is."""
    with pytest.raises(DomainNotAllowed) as caught:
        await harness.open("pages/script_redirect.html")
    assert caught.value.host == "localhost"
