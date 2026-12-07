"""A box below the fold on a page that scrolls smoothly (seen live on Greenhouse)."""

from __future__ import annotations

import pytest

from snoozehire.contracts.tools import ActAction, ActInput
from tests.browser.conftest import Harness

pytestmark = pytest.mark.slow


@pytest.mark.xfail(
    reason="CLICK_POINT_JS (snapshot.py) reads the box while a smooth scroll is still "
    "moving; fixed by scrolling with scroll-behavior auto there (owned elsewhere)",
    strict=False,
)
async def test_a_box_below_the_fold_of_a_smooth_scrolling_page_is_ticked(
    harness: Harness,
) -> None:
    """Seen live (Greenhouse, ``html { scroll-behavior: smooth }``): the first box of a
    question far below the fold failed "element is not visible", because the click point
    was read while the page was still scrolling to it; the job parked as an unanswered
    question though its answer had been found."""
    session = await harness.open("pages/smooth_scroll_checks.html")
    out = await session.act(ActInput(target='css=[id="question_1[]_1"]', action=ActAction.CHECK))
    assert out.ok, out
    assert await session.page.is_checked('[id="question_1[]_1"]')
