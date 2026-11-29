"""Live checks against real sites (``pytest -m live``); skipped by default.

Each test also needs an explicit environment variable, so ``-m live`` alone never hits a
site the person running it did not choose:

* ``SNOOZEHIRE_LIVE_JOBSPY=1``: one Indeed India search through JobSpy (no proxies).
* ``SNOOZEHIRE_LIVE_ATS_BOARD=greenhouse:<token>``: one public board API read.
* ``SNOOZEHIRE_LIVE_CDP_URL=http://127.0.0.1:9222``: one LinkedIn results page in the
  member's own signed-in browser, within a budget of 2 actions.
"""

from __future__ import annotations

import os
from datetime import UTC, datetime

import httpx
import pytest

from snoozehire.contracts.adapters import DiscoveryStatus, SearchQuery, SourceContext
from snoozehire.contracts.policy import BudgetKind
from snoozehire.discovery.fetch import PlaywrightPageFetcher
from snoozehire.discovery.pages import COUNTRIES_EXTRA
from snoozehire.discovery.sources.ats_boards import AtsBoardSource
from snoozehire.discovery.sources.jobspy_boards import JobSpyBoardSource
from snoozehire.discovery.sources.linkedin_search import LinkedInSearchSource
from tests.contracts.fakes import InMemoryPolicy

pytestmark = pytest.mark.live

ANSWERED = {
    DiscoveryStatus.OK,
    DiscoveryStatus.ZERO_RESULTS,
    DiscoveryStatus.BLOCKED,
    DiscoveryStatus.BUDGET_EXHAUSTED,
}


def _env(name: str) -> str:
    value = os.environ.get(name, "").strip()
    if not value:
        pytest.skip(f"set {name} to run this live check")
    return value


def _ctx(policy: InMemoryPolicy) -> SourceContext:
    return SourceContext(member_id="live", policy=policy, now=datetime.now(UTC))


async def test_live_jobspy_indeed() -> None:
    _env("SNOOZEHIRE_LIVE_JOBSPY")
    query = SearchQuery(
        name="live",
        keywords=["software engineer"],
        locations=["Pune"],
        pages=1,
        recency_days=7,
        extras={COUNTRIES_EXTRA: "IN"},
    )
    result = await JobSpyBoardSource("indeed", max_results=10).discover(
        query, _ctx(InMemoryPolicy())
    )
    assert result.status in ANSWERED, result.detail


async def test_live_ats_board() -> None:
    spec = _env("SNOOZEHIRE_LIVE_ATS_BOARD")
    async with httpx.AsyncClient(timeout=20) as client:
        result = await AtsBoardSource(client).discover(
            SearchQuery(name="live", companies=[spec]), _ctx(InMemoryPolicy())
        )
    assert result.status in ANSWERED, result.detail


async def test_live_linkedin_search_within_budget() -> None:
    cdp = _env("SNOOZEHIRE_LIVE_CDP_URL")
    from playwright.async_api import async_playwright

    policy = InMemoryPolicy(limits={BudgetKind.LINKEDIN_ACTIONS_PER_DAY: 2})
    async with async_playwright() as pw:
        browser = await pw.chromium.connect_over_cdp(cdp)
        context = browser.contexts[0] if browser.contexts else await browser.new_context()
        page = await context.new_page()
        try:
            source = LinkedInSearchSource(PlaywrightPageFetcher(page))
            query = SearchQuery(name="live", keywords=["software engineer"], locations=["Pune"])
            result = await source.discover(query, _ctx(policy))
        finally:
            await page.close()
    assert result.status in ANSWERED, result.detail
    assert result.actions_used <= 2
