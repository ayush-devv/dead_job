"""LinkedIn search source: parsing, enrichment, and the S1/S7 policy guarantees."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from testbed.export import SNAPSHOT_DIR

from snoozehire.contracts.adapters import DiscoveryStatus, SearchQuery, SourceContext
from snoozehire.contracts.config import SearchConfig, SnoozeHireConfig
from snoozehire.contracts.errors import (
    AccountHealthWarning,
    AdapterError,
    Blocked,
    DomainNotAllowed,
    KillSwitchEngaged,
    ModulePaused,
)
from snoozehire.contracts.jobs import (
    ApplyRoute,
    ApplyRouteKind,
    JobPosting,
    ParkReason,
    PortalKind,
    SourceKind,
)
from snoozehire.contracts.policy import BudgetKind, ModuleName, PauseReason
from snoozehire.contracts.resume import Level
from snoozehire.discovery.fetch import FetchedPage, HttpPageFetcher
from snoozehire.discovery.guard import LINKEDIN_MODULES, LinkedInBudgetRefused
from snoozehire.discovery.normalize import LINKEDIN_JOB_ID
from snoozehire.discovery.observations import REPOSTED_EXTRA
from snoozehire.discovery.pages import build_query
from snoozehire.discovery.sources.linkedin_search import (
    EASY_APPLY_EXTRA,
    JD_FETCHED_EXTRA,
    LinkedInSearchSource,
    PageProblemKind,
    classify_page,
    parse_job_page,
    parse_search_page,
)
from snoozehire.screening.screener import CLOSED_EXTRA
from tests.contracts.fakes import InMemoryPolicy
from tests.discovery.helpers import FIXTURES, NOW, make_posting
from tests.discovery.localserver import Canned, FixtureFetcher, LocalServer, serve

LI = FIXTURES / "linkedin"


def _page(name: str, url: str, status: int = 200) -> FetchedPage:
    return FetchedPage(url=url, status=status, html=(LI / name).read_text(encoding="utf-8"))


def _router(
    search: dict[str, str] | None = None, jobs: dict[str, str] | None = None
) -> Callable[[str], FetchedPage | None]:
    """Answer search URLs by their ``location`` parameter and job URLs by job ID."""

    def answer(url: str) -> FetchedPage | None:
        parts = urlsplit(url)
        if "/jobs/search" in parts.path:
            location = parse_qs(parts.query).get("location", [""])[0]
            name = (search or {}).get(location)
            return _page(name, url) if name else _page_empty(url)
        job_id = parts.path.rstrip("/").rsplit("/", 1)[-1]
        name = (jobs or {}).get(job_id)
        return _page(name, url) if name else None

    return answer


def _page_empty(url: str) -> FetchedPage:
    return FetchedPage(url=url, status=200, html="<html><body><ul></ul></body></html>")


SEARCH = {"Pune": "search_pune.html", "Hyderabad": "search_hyderabad.html"}
JOBS = {"4000000001": "job_4000000001.html", "4000000004": "job_4000000004.html"}


def _query(**fields: object) -> SearchQuery:
    data: dict[str, object] = {
        "name": "backend",
        "keywords": ["backend engineer", "python"],
        "locations": ["Pune", "Hyderabad"],
        "pages": 2,
        "recency_days": 7,
    }
    data.update(fields)
    return SearchQuery.model_validate(data)


def _ctx(policy: InMemoryPolicy) -> SourceContext:
    return SourceContext(member_id="asha", policy=policy, now=NOW)


@pytest.fixture
def sleeps() -> list[float]:
    return []


def _source(fetcher: FixtureFetcher, sleeps: list[float], **kwargs: object) -> LinkedInSearchSource:
    async def record(seconds: float) -> None:
        sleeps.append(seconds)

    return LinkedInSearchSource(fetcher, sleep=record, pacing_seconds=4.0, **kwargs)  # type: ignore[arg-type]


# --------------------------------------------------------------------------- parsing


def test_parse_guest_search_page() -> None:
    cards = parse_search_page((LI / "search_pune.html").read_text())
    assert [c.job_id for c in cards] == ["4000000001", "4000000002", "4000000003", "4000000004"]
    first = cards[0]
    assert (first.title, first.company, first.location) == (
        "Backend Engineer II",
        "Acme Careers Testbed",
        "Pune, Maharashtra, India",
    )
    assert first.easy_apply
    assert not first.reposted
    assert first.posted == "2026-11-27"
    assert cards[2].reposted
    assert not cards[1].easy_apply


def test_parse_signed_in_search_page() -> None:
    cards = parse_search_page((LI / "search_hyderabad.html").read_text())
    assert [c.job_id for c in cards] == ["4000000011", "4000000001"]
    assert cards[0].title == "Full Stack Developer"
    assert cards[0].company == "Acme Careers Testbed"
    assert cards[0].easy_apply
    assert cards[0].url == "https://www.linkedin.com/jobs/view/4000000011/?eBP=x"


def test_parse_job_pages() -> None:
    easy = parse_job_page((LI / "job_4000000001.html").read_text())
    assert easy.easy_apply
    assert "FastAPI and PostgreSQL" in easy.description
    assert easy.seniority == "Mid-Senior level"
    assert easy.employment_type == "Full-time"
    external = parse_job_page((LI / "job_4000000004.html").read_text())
    assert not external.easy_apply
    assert external.apply_url == "https://boards.greenhouse.io/hooli/jobs/5550001?gh_src=linkedin"
    closed = parse_job_page((LI / "job_closed.html").read_text())
    assert closed.closed


def test_parse_testbed_job_pages() -> None:
    """The testbed's LinkedIn job page (kept current by testbed/tests/test_snapshots.py):
    the top card's off-site Apply link is the careers-portal URL (B1)."""
    offsite = parse_job_page((SNAPSHOT_DIR / "linkedin_job_offsite.html").read_text())
    assert not offsite.easy_apply
    assert offsite.apply_url == "http://127.0.0.1:8000/jobs/backend-1"
    assert offsite.title == "Backend Engineer II"
    easy = parse_job_page((SNAPSHOT_DIR / "linkedin_job_easy_apply.html").read_text())
    assert easy.easy_apply
    assert easy.apply_url is None
    closed = parse_job_page((SNAPSHOT_DIR / "linkedin_job_closed.html").read_text())
    assert closed.closed


def test_parse_late_2026_search_results() -> None:
    """LinkedIn's /jobs/search-results layout (seen live on 1 December 2026): no
    data-job-id and obfuscated classes, so the first live run read 0 cards from 25."""
    cards = parse_search_page((LI / "search_results_2026.html").read_text())
    assert [c.job_id for c in cards] == ["4100000001", "4100000002", "4100000003"]
    first, second, third = cards
    # The selected card's screen-reader copy ("Selected, ...") is not the title.
    assert (first.title, first.company, first.location) == (
        "Backend Engineer I",
        "Acme Careers Testbed",
        "Pune (Hybrid)",
    )
    assert first.posted == "2 hours ago"
    assert first.url == "https://www.linkedin.com/jobs/view/4100000001/"
    assert not first.easy_apply
    assert (second.title, second.company, second.location) == (
        "Java Developer",
        "Globex Labs Testbed",
        "Hyderabad (On-site)",
    )
    assert second.easy_apply
    assert second.reposted
    assert second.posted == "3 days ago"
    assert (third.title, third.company, third.location) == (
        "Software Engineer",
        "Initech Testbed",
        "",
    )


def test_parse_late_2026_job_pages() -> None:
    external = parse_job_page((LI / "job_view_2026.html").read_text())
    assert external.title == "Backend Engineer I"
    assert external.company == "Acme Careers Testbed"
    assert external.location == "Pune, Maharashtra, India"
    assert external.posted == "2 hours ago"
    # Unwrapped from LinkedIn's /safety/go redirect (B1, BF16).
    assert external.apply_url == "https://boards.greenhouse.io/acme/jobs/7770001"
    # "Easy Apply" in the similar-jobs list is not this job's apply control.
    assert not external.easy_apply
    assert not external.closed
    assert "Java, Spring Boot and Kafka" in external.description
    assert "millions of merchants" in external.description
    assert not external.description.startswith("About the job")
    easy = parse_job_page((LI / "job_view_2026_easy_apply.html").read_text())
    assert (easy.title, easy.company) == ("Java Developer", "Globex Labs Testbed")
    assert easy.easy_apply
    assert easy.apply_url is None
    assert easy.description == ""  # not scrolled yet: the fetcher scrolls until it shows


def test_company_website_apply_behind_a_button_comes_from_the_embedded_data() -> None:
    """Late 2026: "Apply on company website" can be a plain button that opens a safety
    dialog; the URL is only in the page's data, next to the job's ID (B1)."""
    html = (LI / "job_view_2026_offsite_button.html").read_text()
    details = parse_job_page(html, "4100000003")
    assert not details.easy_apply
    assert details.apply_url == (
        "https://careers.initech.example/jobview/full-stack-engineer-2026"
        "?source=linkedin&medium=PremiumJobPosting"
    )
    # A similar job's URL on the same page is never taken.
    assert parse_job_page(html, "4100000099").apply_url == "https://jobs.globex.example/apply/99"
    assert parse_job_page(html, "4100000042").apply_url is None
    assert parse_job_page(html).apply_url is None  # two different URLs, no ID: none


@pytest.mark.parametrize(
    "button",
    [
        '<a class="jobs-apply-button apply-button--offsite" data-apply-type="offsite"'
        ' href="https://careers.example.com/jobs/7">Apply</a>',
        '<a class="artdeco-button apply-button--offsite" href="https://careers.example.com/jobs/7">'
        "Apply</a>",
        '<a class="jobs-apply-button" data-apply-type="offsite"'
        ' href="https://www.linkedin.com/jobs/view/externalApply/7?url=https%3A%2F%2Fcareers'
        '.example.com%2Fjobs%2F7">Apply</a>',
    ],
)
def test_offsite_apply_link_variants(button: str) -> None:
    details = parse_job_page(f"<html><body><section>{button}</section></body></html>")
    assert details.apply_url == "https://careers.example.com/jobs/7"


@pytest.mark.parametrize(
    "button",
    [
        '<a class="jobs-apply-button apply-button--offsite" href="/jobs/backend-1">Apply</a>',
        '<a class="apply-button--offsite" href="javascript:void(0)">Apply</a>',
        '<button class="jobs-apply-button" data-apply-type="easy_apply">Easy Apply</button>',
    ],
)
def test_no_offsite_url_without_an_absolute_http_link(button: str) -> None:
    assert parse_job_page(f"<html><body>{button}</body></html>").apply_url is None


def test_classify_pages() -> None:
    warning = _page("warning.html", "https://www.linkedin.com/feed/")
    problem = classify_page(warning, has_content=False)
    assert problem is not None
    assert problem.kind is PageProblemKind.ACCOUNT_WARNING
    checkpoint = FetchedPage("https://www.linkedin.com/checkpoint/challenge/x", 200, "")
    assert classify_page(checkpoint, has_content=True) is not None
    wall = _page("authwall.html", "https://www.linkedin.com/jobs/search/")
    wall_problem = classify_page(wall, has_content=False)
    assert wall_problem is not None
    assert wall_problem.kind is PageProblemKind.SIGN_IN_REQUIRED
    limited = classify_page(FetchedPage("https://www.linkedin.com/x", 999, ""), has_content=False)
    assert limited is not None
    assert limited.kind is PageProblemKind.RATE_LIMITED
    jd = FetchedPage(
        "https://www.linkedin.com/jobs/view/1/", 200, "<p>security verification team</p>"
    )
    assert classify_page(jd, has_content=True) is None


def test_search_url_uses_linkedin_filters() -> None:
    source = LinkedInSearchSource(FixtureFetcher(lambda _: None))
    url = source.search_url(_query(remote=True, levels=[Level.SDE_2, Level.SENIOR]), "Pune", 2)
    params = parse_qs(urlsplit(url).query)
    assert params["keywords"] == ['"backend engineer" OR python']
    assert params["location"] == ["Pune"]
    assert params["f_TPR"] == ["r604800"]
    assert params["f_WT"] == ["2"]
    assert params["f_E"] == ["3,4"]
    assert params["start"] == ["50"]
    assert "f_AL" not in params


def test_an_easy_apply_search_uses_linkedins_easy_apply_filter(
    asha_config: SnoozeHireConfig,
) -> None:
    """The member's Easy Apply search (``easy_apply: true``) asks LinkedIn for Easy
    Apply jobs only, the kind that applied best so far."""
    search = SearchConfig(name="easy", keywords=["backend engineer"], easy_apply=True)
    query = build_query(search, asha_config)
    source = LinkedInSearchSource(FixtureFetcher(lambda _: None))
    params = parse_qs(urlsplit(source.search_url(query, "Pune", 0)).query)
    assert params["f_AL"] == ["true"]


# --------------------------------------------------------------------------- discover


async def test_discover_reads_pages_and_builds_cards(sleeps: list[float]) -> None:
    policy = InMemoryPolicy()
    fetcher = FixtureFetcher(_router(SEARCH))
    result = await _source(fetcher, sleeps).discover(_query(), _ctx(policy))
    assert result.status is DiscoveryStatus.OK
    assert result.actions_used == 2
    assert result.pages_fetched == 2
    assert len(fetcher.calls) == 2
    assert policy.used[("asha", BudgetKind.LINKEDIN_ACTIONS_PER_DAY, None)] == 2
    ids = [p.extras[LINKEDIN_JOB_ID] for p in result.postings]
    assert ids == ["4000000001", "4000000002", "4000000003", "4000000004", "4000000011"]
    first = result.postings[0]
    assert first.apply_route.kind is ApplyRouteKind.LINKEDIN_EASY_APPLY
    assert first.apply_route.portal is PortalKind.LINKEDIN
    assert first.apply_route.url == "https://www.linkedin.com/jobs/view/4000000001/"
    assert first.extras[JD_FETCHED_EXTRA] == "false"
    assert first.extras[EASY_APPLY_EXTRA] == "true"
    assert first.locations[0].city == "Pune"
    assert first.description == ""
    assert first.source_refs[0].source is SourceKind.LINKEDIN_SEARCH
    assert first.source_refs[0].seen_at == NOW
    assert result.postings[2].extras[REPOSTED_EXTRA] == "true"
    assert result.postings[2].posted_at is not None
    assert sleeps == [4.0]  # paced between loads, not before the first


async def test_short_pages_stop_paging_a_location(sleeps: list[float]) -> None:
    fetcher = FixtureFetcher(_router(SEARCH))
    result = await _source(fetcher, sleeps).discover(_query(pages=6), _ctx(InMemoryPolicy()))
    assert len(fetcher.calls) == 2  # both locations returned fewer than 25 cards
    assert result.status is DiscoveryStatus.OK


async def test_zero_results(sleeps: list[float]) -> None:
    fetcher = FixtureFetcher(_router({}))
    result = await _source(fetcher, sleeps).discover(_query(pages=1), _ctx(InMemoryPolicy()))
    assert result.status is DiscoveryStatus.ZERO_RESULTS
    assert result.postings == []


def _country_wide_page(url: str) -> FetchedPage:
    """A late-2026 results page that ignores ``location``: 25 cards chosen by ``start``."""
    start = int(parse_qs(urlsplit(url).query).get("start", ["0"])[0])
    cards = "".join(
        f'<div role="button" componentkey="job-card-component-ref-{4200000000 + n}">'
        f"<div><div><p>Backend Engineer {n}</p></div><div><p>Company {n} Testbed</p></div>"
        f"<p>Pune</p></div><div><p>Promoted</p></div></div>"
        for n in range(start, start + 25)
    )
    return FetchedPage(url=url, status=200, html=f"<html><body><main>{cards}</main></body></html>")


async def test_a_search_that_ignores_the_city_pages_on_instead(sleeps: list[float]) -> None:
    """LinkedIn's late-2026 search shows one country-wide list for every city name (seen
    live on 1 December 2026): reading it once per city found the same 25 jobs four times.
    After the first repeat, the rest of the page budget reads the next pages."""
    fetcher = FixtureFetcher(_country_wide_page)
    query = _query(locations=["Pune", "Hyderabad", "Bengaluru", "Noida"], pages=4)
    result = await _source(fetcher, sleeps).discover(query, _ctx(InMemoryPolicy()))
    assert result.status is DiscoveryStatus.OK
    assert result.actions_used == 4  # the page budget is kept
    starts = [parse_qs(urlsplit(u).query).get("start", ["0"])[0] for u in fetcher.calls]
    assert starts == ["0", "0", "25", "50"]  # Pune, Hyderabad (a repeat), then Pune 2 and 3
    assert len(result.postings) == 75


async def test_a_search_that_honours_the_city_keeps_one_page_per_city(
    sleeps: list[float],
) -> None:
    fetcher = FixtureFetcher(_router(SEARCH))
    result = await _source(fetcher, sleeps).discover(_query(pages=2), _ctx(InMemoryPolicy()))
    cities = [parse_qs(urlsplit(u).query)["location"][0] for u in fetcher.calls]
    assert cities == ["Pune", "Hyderabad"]
    assert result.status is DiscoveryStatus.OK


async def test_no_keywords_means_no_page_loads(sleeps: list[float]) -> None:
    fetcher = FixtureFetcher(_router(SEARCH))
    query = SearchQuery(name="companies", companies=["lever:acme"])
    result = await _source(fetcher, sleeps).discover(query, _ctx(InMemoryPolicy()))
    assert result.status is DiscoveryStatus.ZERO_RESULTS
    assert fetcher.calls == []


# --------------------------------------------------------------------------- S1 budget


async def test_budget_refusal_means_no_fetch(sleeps: list[float]) -> None:
    policy = InMemoryPolicy(limits={BudgetKind.LINKEDIN_ACTIONS_PER_DAY: 0})
    fetcher = FixtureFetcher(_router(SEARCH))
    result = await _source(fetcher, sleeps).discover(_query(), _ctx(policy))
    assert result.status is DiscoveryStatus.BUDGET_EXHAUSTED
    assert fetcher.calls == []
    assert result.postings == []
    assert result.actions_used == 0


async def test_budget_limit_n_gives_exactly_n_page_loads(sleeps: list[float]) -> None:
    policy = InMemoryPolicy(limits={BudgetKind.LINKEDIN_ACTIONS_PER_DAY: 1})
    fetcher = FixtureFetcher(_router(SEARCH))
    result = await _source(fetcher, sleeps).discover(_query(), _ctx(policy))
    assert len(fetcher.calls) == 1
    assert result.status is DiscoveryStatus.BUDGET_EXHAUSTED
    assert result.actions_used == 1
    assert len(result.postings) == 4  # what the one allowed page found is kept
    assert policy.used[("asha", BudgetKind.LINKEDIN_ACTIONS_PER_DAY, None)] == 1


async def test_kill_switch_stops_before_any_load(sleeps: list[float]) -> None:
    policy = InMemoryPolicy()
    await policy.kill_switch.engage(member_id=None, reason="test", actor="member:asha")
    fetcher = FixtureFetcher(_router(SEARCH))
    with pytest.raises(KillSwitchEngaged):
        await _source(fetcher, sleeps).discover(_query(), _ctx(policy))
    assert fetcher.calls == []


async def test_paused_module_stops_before_any_load(sleeps: list[float]) -> None:
    policy = InMemoryPolicy()
    await policy.pause("asha", ModuleName.DISCOVERY, PauseReason.MANUAL)
    fetcher = FixtureFetcher(_router(SEARCH))
    with pytest.raises(ModulePaused):
        await _source(fetcher, sleeps).discover(_query(), _ctx(policy))
    assert fetcher.calls == []


# --------------------------------------------------------------------------- S7 warnings


async def test_warning_page_pauses_every_linkedin_module(sleeps: list[float]) -> None:
    policy = InMemoryPolicy()
    fetcher = FixtureFetcher(lambda url: _page("warning.html", url))
    source = _source(fetcher, sleeps)
    result = await source.discover(_query(), _ctx(policy))
    assert result.status is DiscoveryStatus.BLOCKED
    assert result.detail.startswith("account_warning")
    assert len(fetcher.calls) == 1  # stops at once, no retry around it
    for module in LINKEDIN_MODULES:
        assert await policy.paused_reason("asha", module) is PauseReason.LINKEDIN_WARNING
    assert await policy.paused_reason("asha", ModuleName.MONITOR) is None
    with pytest.raises(ModulePaused):
        await source.discover(_query(), _ctx(policy))


async def test_sign_in_wall_and_rate_limit_are_blocked(sleeps: list[float]) -> None:
    policy = InMemoryPolicy()
    wall = FixtureFetcher(lambda url: _page("authwall.html", url))
    result = await _source(wall, sleeps).discover(_query(), _ctx(policy))
    assert result.status is DiscoveryStatus.BLOCKED
    assert "sign_in_required" in result.detail
    assert await policy.paused_reason("asha", ModuleName.DISCOVERY) is None
    limited = FixtureFetcher(lambda url: FetchedPage(url, 999, ""))
    result = await _source(limited, sleeps).discover(_query(), _ctx(policy))
    assert result.status is DiscoveryStatus.BLOCKED
    assert "rate_limited" in result.detail


async def test_fetch_error_is_reported(sleeps: list[float]) -> None:
    fetcher = FixtureFetcher(lambda _: None)
    result = await _source(fetcher, sleeps).discover(_query(), _ctx(InMemoryPolicy()))
    assert result.status is DiscoveryStatus.ERROR


async def test_domain_pinning(sleeps: list[float]) -> None:
    policy = InMemoryPolicy()
    fetcher = FixtureFetcher(_router(SEARCH))
    source = _source(fetcher, sleeps, base_url="https://evil.example")
    with pytest.raises(DomainNotAllowed):
        await source.discover(_query(), _ctx(policy))
    assert fetcher.calls == []
    assert policy.used == {}


async def test_redirect_off_the_pinned_hosts_is_not_read(sleeps: list[float]) -> None:
    """S3: a page that lands on another host is discarded, even with job-like HTML."""
    evil = FixtureFetcher(
        lambda _: FetchedPage(
            url="https://evil.example/jobs", status=200, html=(LI / "search_pune.html").read_text()
        )
    )
    result = await _source(evil, sleeps).discover(_query(), _ctx(InMemoryPolicy()))
    assert result.status is DiscoveryStatus.ERROR
    assert "redirected off the pinned hosts" in result.detail
    assert result.postings == []
    with pytest.raises(AdapterError):
        await _source(evil, sleeps).enrich(_card("4000000001"), _ctx(InMemoryPolicy()))


# --------------------------------------------------------------------------- enrich (A3)


def _card(job_id: str) -> JobPosting:
    return make_posting(
        source=SourceKind.LINKEDIN_SEARCH,
        job_id=job_id,
        description="",
        url=f"https://www.linkedin.com/jobs/view/{job_id}/",
        extras={LINKEDIN_JOB_ID: job_id, JD_FETCHED_EXTRA: "false"},
    )


async def test_enrich_easy_apply(sleeps: list[float]) -> None:
    policy = InMemoryPolicy()
    fetcher = FixtureFetcher(_router(jobs=JOBS))
    source = _source(fetcher, sleeps)
    card = _card("4000000001")
    assert source.can_enrich(card)
    enriched = await source.enrich(card, _ctx(policy))
    assert "FastAPI and PostgreSQL" in enriched.description
    assert enriched.apply_route.kind is ApplyRouteKind.LINKEDIN_EASY_APPLY
    assert enriched.extras[JD_FETCHED_EXTRA] == "true"
    assert enriched.seniority == "Mid-Senior level"
    assert enriched.source_refs == card.source_refs
    assert policy.used[("asha", BudgetKind.LINKEDIN_ACTIONS_PER_DAY, None)] == 1


async def test_enrich_keeps_direct_external_apply_url(sleeps: list[float]) -> None:
    fetcher = FixtureFetcher(_router(jobs=JOBS))
    enriched = await _source(fetcher, sleeps).enrich(_card("4000000004"), _ctx(InMemoryPolicy()))
    assert enriched.apply_route.kind is ApplyRouteKind.EXTERNAL_PORTAL
    assert enriched.apply_route.portal is PortalKind.GREENHOUSE
    assert (
        enriched.apply_route.url
        == "https://boards.greenhouse.io/hooli/jobs/5550001?gh_src=linkedin"
    )


async def test_enrich_routes_testbed_offsite_job_to_the_careers_portal(
    sleeps: list[float],
) -> None:
    """B1: a LinkedIn job whose Apply goes off-site becomes an EXTERNAL_PORTAL route to
    the careers page, so the careers adapter (not LinkedIn Easy Apply) applies."""
    html = (SNAPSHOT_DIR / "linkedin_job_offsite.html").read_text()
    fetcher = FixtureFetcher(lambda url: FetchedPage(url=url, status=200, html=html))
    # What a search card without "Easy Apply" carries before its job page is read.
    card = _card("4100000001").model_copy(
        update={
            "apply_route": ApplyRoute(
                kind=ApplyRouteKind.UNKNOWN,
                url="https://www.linkedin.com/jobs/view/4100000001/",
                portal=PortalKind.LINKEDIN,
            )
        }
    )
    enriched = await _source(fetcher, sleeps).enrich(card, _ctx(InMemoryPolicy()))
    assert enriched.apply_route.kind is ApplyRouteKind.EXTERNAL_PORTAL
    assert enriched.apply_route.url == "http://127.0.0.1:8000/jobs/backend-1"
    assert enriched.apply_route.portal is PortalKind.UNKNOWN  # the adapter detects it (B1)
    assert enriched.extras[EASY_APPLY_EXTRA] == "false"
    assert "FastAPI and PostgreSQL" in enriched.description


async def test_enrich_closed_posting(sleeps: list[float]) -> None:
    fetcher = FixtureFetcher(_router(jobs={"4000000011": "job_closed.html"}))
    enriched = await _source(fetcher, sleeps).enrich(_card("4000000011"), _ctx(InMemoryPolicy()))
    assert enriched.extras[CLOSED_EXTRA] == "true"


async def test_enrich_alert_posting_by_linkedin_id(sleeps: list[float]) -> None:
    alert = make_posting(
        source=SourceKind.JOB_ALERT_EMAIL,
        job_id="4000000001",
        description="",
        extras={LINKEDIN_JOB_ID: "4000000001"},
    )
    fetcher = FixtureFetcher(_router(jobs=JOBS))
    source = _source(fetcher, sleeps)
    assert source.can_enrich(alert)
    enriched = await source.enrich(alert, _ctx(InMemoryPolicy()))
    assert enriched.description
    assert fetcher.calls == ["https://www.linkedin.com/jobs/view/4000000001/"]
    assert not source.can_enrich(make_posting())


async def test_enrich_refused_budget_fetches_nothing(sleeps: list[float]) -> None:
    policy = InMemoryPolicy(limits={BudgetKind.LINKEDIN_ACTIONS_PER_DAY: 0})
    fetcher = FixtureFetcher(_router(jobs=JOBS))
    with pytest.raises(LinkedInBudgetRefused):
        await _source(fetcher, sleeps).enrich(_card("4000000001"), _ctx(policy))
    assert fetcher.calls == []


async def test_enrich_warning_and_wall(sleeps: list[float]) -> None:
    policy = InMemoryPolicy()
    warn = FixtureFetcher(lambda url: _page("warning.html", url))
    with pytest.raises(AccountHealthWarning):
        await _source(warn, sleeps).enrich(_card("4000000001"), _ctx(policy))
    assert await policy.paused_reason("asha", ModuleName.APPLY) is PauseReason.LINKEDIN_WARNING
    wall = FixtureFetcher(lambda url: _page("authwall.html", url))
    with pytest.raises(Blocked) as info:
        await _source(wall, sleeps).enrich(_card("4000000001"), _ctx(InMemoryPolicy()))
    assert info.value.reason is ParkReason.SIGN_IN_REQUIRED


# --------------------------------------------------------------------------- local HTTP


async def test_over_local_http_with_the_httpx_fetcher(sleeps: list[float]) -> None:
    """The real HttpPageFetcher path against a loopback server (testbed style)."""

    def search(path: str, query: Mapping[str, list[str]]) -> Canned | None:
        if path == "/jobs/search/" and query.get("location") == ["Pune"]:
            return Canned((LI / "search_pune.html").read_text(), content_type="text/html")
        return None

    server = LocalServer(handlers=[search])
    with serve(server) as running:
        async with httpx.AsyncClient(timeout=5) as client:
            source = LinkedInSearchSource(
                HttpPageFetcher(client),
                base_url=running.base_url,
                allowed_hosts=["127.0.0.1"],
                sleep=_no_sleep,
            )
            result = await source.discover(
                _query(locations=["Pune"], pages=1), _ctx(InMemoryPolicy())
            )
    assert result.status is DiscoveryStatus.OK
    assert len(result.postings) == 4
    assert running.requests[0].startswith("/jobs/search/?")


async def _no_sleep(seconds: float) -> None:
    del seconds


def test_fixture_files_use_only_synthetic_data() -> None:
    for path in Path(LI).glob("*.html"):
        text = path.read_text(encoding="utf-8").lower()
        assert "@gmail.com" not in text, path


def test_an_hour_window_overrides_days_for_the_fresh_run() -> None:
    """The fresh-jobs run asks LinkedIn for the last few hours only, newest first."""
    source = LinkedInSearchSource(FixtureFetcher(lambda _: None))
    params = parse_qs(urlsplit(source.search_url(_query(recency_hours=3), "Pune", 0)).query)
    assert params["f_TPR"] == ["r10800"]
    assert params["sortBy"] == ["DD"]
