"""``GatedSession.html`` survives a page that is mid-navigation (a script redirect)
instead of failing the whole job workflow with a Playwright error."""

from __future__ import annotations

from typing import Any

import pytest
from playwright.async_api import Error as PlaywrightError

from tests.browser.conftest import Harness

pytestmark = pytest.mark.slow

_NAVIGATING = (
    "Page.content: Unable to retrieve content because the page is navigating "
    "and changing the content."
)


def _flaky_content(page: Any, failures: int) -> list[int]:
    real = page.content
    calls = [0]

    async def content() -> str:
        calls[0] += 1
        if calls[0] <= failures:
            raise PlaywrightError(_NAVIGATING)
        return await real()

    page.content = content
    return calls


async def test_html_reads_again_after_a_navigation(harness: Harness) -> None:
    session = await harness.open("pages/form.html")
    calls = _flaky_content(session.page, failures=2)
    html = await session.html()
    assert "<form" in html
    assert calls[0] == 3


async def test_html_gives_up_when_the_page_never_settles(harness: Harness) -> None:
    session = await harness.open("pages/form.html")
    _flaky_content(session.page, failures=99)
    with pytest.raises(PlaywrightError, match="is navigating"):
        await session.html()


async def test_html_does_not_swallow_other_errors(harness: Harness) -> None:
    session = await harness.open("pages/form.html")
    calls = [0]

    async def content() -> str:
        calls[0] += 1
        raise PlaywrightError("Target page, context or browser has been closed")

    session.page.content = content  # type: ignore[method-assign]
    with pytest.raises(PlaywrightError, match="closed"):
        await session.html()
    assert calls[0] == 1
