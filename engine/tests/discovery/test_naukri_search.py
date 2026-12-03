"""Naukri search pages in the member's own browser (fictional result page, no network)."""

from __future__ import annotations

from pathlib import Path

import pytest

from snoozehire.contracts.adapters import DiscoveryStatus, SearchQuery, SourceContext
from snoozehire.contracts.config import SearchConfig, SnoozeHireConfig
from snoozehire.contracts.jobs import ApplyRouteKind, PortalKind, SourceKind
from snoozehire.contracts.policy import BudgetKind
from snoozehire.discovery.factory import build_registry
from snoozehire.discovery.fetch import FetchedPage
from snoozehire.discovery.sources.naukri_search import NaukriSearchSource, parse_search_page
from tests.contracts.fakes import InMemoryPolicy
from tests.discovery.helpers import NOW
from tests.discovery.localserver import FixtureFetcher

PAGE = (
    Path(__file__).resolve().parents[1] / "fixtures/discovery/naukri/search_python_pune.html"
).read_text("utf-8")
BASE = "https://www.naukri.com"


def _ctx(policy: InMemoryPolicy | None = None) -> SourceContext:
    return SourceContext(member_id="asha", policy=policy or InMemoryPolicy(), now=NOW)


async def _no_sleep(seconds: float) -> None:
    del seconds


def _fetcher(html: str = PAGE, status: int = 200) -> FixtureFetcher:
    return FixtureFetcher(lambda url: FetchedPage(url=url, status=status, html=html))


def test_cards_are_read_in_both_layouts() -> None:
    cards = parse_search_page(PAGE, base_url=BASE)
    assert [(c.job_id, c.title, c.company, c.location, c.experience) for c in cards] == [
        ("261126900101", "Python Developer", "Globex", "Pune", "2-5 Yrs"),
        ("261126900102", "Backend Engineer - Python", "Initech", "Pune, Mumbai", "1-3 Yrs"),
        ("261126900103", "Python Engineer", "Hooli", "Pune", "3-6 Yrs"),
    ]
    first = cards[0]
    assert first.url == (
        "https://www.naukri.com/job-listings-python-developer-globex-pune-2-to-5-years-261126900101"
    )
    assert cards[1].url.startswith("https://www.naukri.com/job-listings-backend-engineer")


async def test_search_finds_naukri_jobs_within_the_naukri_budget() -> None:
    policy = InMemoryPolicy()
    fetcher = _fetcher()
    source = NaukriSearchSource(fetcher, sleep=_no_sleep)
    query = SearchQuery(name="py", keywords=["python developer"], locations=["Pune"], pages=1)
    result = await source.discover(query, _ctx(policy))
    assert result.status is DiscoveryStatus.OK
    assert fetcher.calls == [
        "https://www.naukri.com/python-developer-jobs-in-pune?k=python+developer&l=Pune"
    ]
    posting = result.postings[0]
    assert posting.apply_route.kind is ApplyRouteKind.EXTERNAL_PORTAL
    assert posting.apply_route.portal is PortalKind.NAUKRI
    assert posting.source_refs[0].source is SourceKind.NAUKRI_SEARCH
    assert len(result.postings) == 3
    assert policy.used[("asha", BudgetKind.NAUKRI_ACTIONS_PER_DAY, None)] == 1


async def test_a_spent_naukri_budget_opens_nothing() -> None:
    policy = InMemoryPolicy(limits={BudgetKind.NAUKRI_ACTIONS_PER_DAY: 0})
    fetcher = _fetcher()
    query = SearchQuery(name="py", keywords=["python"], locations=["Pune"])
    result = await NaukriSearchSource(fetcher, sleep=_no_sleep).discover(query, _ctx(policy))
    assert result.status is DiscoveryStatus.BUDGET_EXHAUSTED
    assert fetcher.calls == []


@pytest.mark.parametrize(
    ("html", "status"),
    [
        ("<html><body>Access Denied</body></html>", 403),
        ("<html><body>We noticed unusual activity on your account.</body></html>", 200),
    ],
)
async def test_a_block_is_never_zero_results(html: str, status: int) -> None:
    query = SearchQuery(name="py", keywords=["python"], locations=["Pune"])
    source = NaukriSearchSource(_fetcher(html, status), sleep=_no_sleep)
    result = await source.discover(query, _ctx())
    assert result.status is DiscoveryStatus.BLOCKED, result
    assert result.postings == []


async def test_pages_are_paced_with_a_fixed_interval() -> None:
    waits: list[float] = []

    async def sleep(seconds: float) -> None:
        waits.append(seconds)

    query = SearchQuery(name="py", keywords=["python"], locations=["Pune", "Mumbai"], pages=2)
    await NaukriSearchSource(_fetcher(), pacing_seconds=6.0, sleep=sleep).discover(query, _ctx())
    assert waits == [6.0]


def test_the_source_runs_only_for_a_naukri_search_in_the_members_browser() -> None:
    config = SnoozeHireConfig(
        searches=[SearchConfig(name="n", source=SourceKind.NAUKRI_SEARCH, keywords=["python"])]
    )
    assert build_registry(config, naukri_fetcher=_fetcher()).names() == ["naukri_search"]
    assert build_registry(config).names() == []  # no browser: nothing reads Naukri
    assert build_registry(SnoozeHireConfig(), naukri_fetcher=_fetcher()).names() == []


def test_an_hour_window_asks_naukri_for_one_day() -> None:
    """Naukri filters by whole days: the fresh-jobs run asks for the last day."""
    source = NaukriSearchSource(FixtureFetcher(lambda _: None), sleep=_no_sleep)
    query = SearchQuery(name="n", keywords=["python developer"], recency_hours=3, recency_days=7)
    assert "jobAge=1" in source.search_url(query, "pune", 0)
    assert "jobAge=7" in source.search_url(query.model_copy(update={"recency_hours": None}), "", 0)
