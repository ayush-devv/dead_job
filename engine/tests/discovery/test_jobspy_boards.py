"""JobSpy boards source: blocked vs zero results, no proxies, no LinkedIn, no emails (BF16)."""

from __future__ import annotations

import inspect
import json
from collections.abc import Callable

import pytest

from snoozehire.contracts.adapters import DiscoveryStatus, SearchQuery, SourceContext
from snoozehire.contracts.errors import KillSwitchEngaged
from snoozehire.contracts.jobs import (
    ApplyRouteKind,
    PortalKind,
    SalarySource,
    SourceKind,
    WorkMode,
)
from snoozehire.discovery.pages import COUNTRIES_EXTRA
from snoozehire.discovery.sources import jobspy_boards
from snoozehire.discovery.sources.jobspy_boards import (
    JobSpyBoardSource,
    JobSpyRequest,
    JobSpyResponse,
    default_sites,
    is_blocked_message,
)
from tests.contracts.fakes import InMemoryPolicy
from tests.discovery.helpers import FIXTURES, NOW

JS = FIXTURES / "jobspy"


def _records(name: str) -> list[dict[str, object]]:
    data: list[dict[str, object]] = json.loads((JS / name).read_text(encoding="utf-8"))
    return data


class Recorder:
    """A fixture scraper that records every request."""

    def __init__(self, answer: Callable[[JobSpyRequest], JobSpyResponse]) -> None:
        self.answer = answer
        self.requests: list[JobSpyRequest] = []

    def __call__(self, request: JobSpyRequest) -> JobSpyResponse:
        self.requests.append(request)
        return self.answer(request)


async def _no_sleep(seconds: float) -> None:
    del seconds


def _query(**fields: object) -> SearchQuery:
    data: dict[str, object] = {
        "name": "backend",
        "keywords": ["backend engineer"],
        "locations": ["Pune"],
        "pages": 2,
        "recency_days": 3,
        "extras": {COUNTRIES_EXTRA: "IN"},
    }
    data.update(fields)
    return SearchQuery.model_validate(data)


def _ctx(policy: InMemoryPolicy | None = None) -> SourceContext:
    return SourceContext(member_id="asha", policy=policy or InMemoryPolicy(), now=NOW)


def _source(site: str, scraper: Recorder) -> JobSpyBoardSource:
    return JobSpyBoardSource(site, scraper=scraper, sleep=_no_sleep)


async def test_maps_rows_to_postings() -> None:
    scraper = Recorder(lambda _: JobSpyResponse(_records("indeed_pune.json")))
    result = await _source("indeed", scraper).discover(_query(), _ctx())
    assert result.status is DiscoveryStatus.OK
    assert result.source == "jobspy_indeed"
    assert len(result.postings) == 2  # the row without a company is dropped
    first, remote = result.postings
    assert first.apply_route.url == "https://boards.greenhouse.io/acme/jobs/5550101?gh_src=indeed"
    assert first.apply_route.portal is PortalKind.GREENHOUSE
    assert first.apply_route.kind is ApplyRouteKind.EXTERNAL_PORTAL
    assert first.extras["board_url"] == "https://in.indeed.com/viewjob?jk=0a1b2c3d4e5f6071"
    assert first.source_refs[0].source is SourceKind.JOBSPY
    assert first.source_refs[0].source_job_id == "indeed:in-0a1b2c3d4e5f6071"
    assert first.locations[0].city == "Pune"
    assert first.locations[0].country == "IN"
    assert first.salary is not None
    assert first.salary.source is SalarySource.DIRECT
    assert first.salary.max_amount == 3_500_000
    assert first.posted_at is not None
    assert first.company_about
    assert remote.work_mode is WorkMode.REMOTE
    assert remote.locations[0].remote
    assert remote.locations[0].country == "IN"  # the search country fills the gap
    assert remote.salary is not None
    assert remote.salary.source is SalarySource.DESCRIPTION


async def test_scraped_emails_are_never_stored() -> None:
    scraper = Recorder(lambda _: JobSpyResponse(_records("indeed_pune.json")))
    result = await _source("indeed", scraper).discover(_query(), _ctx())
    dumped = json.dumps([p.model_dump(mode="json") for p in result.postings])
    assert "hiring.manager@example.com" not in dumped


async def test_request_planning() -> None:
    scraper = Recorder(lambda _: JobSpyResponse([]))
    query = _query(keywords=["backend engineer", "python"], locations=["Pune", "Hyderabad"])
    await _source("indeed", scraper).discover(query, _ctx())
    assert len(scraper.requests) == 4
    request = scraper.requests[0]
    assert (request.site, request.search_term, request.location) == (
        "indeed",
        "backend engineer",
        "Pune",
    )
    assert request.country == "IN"
    assert request.country_indeed == "india"
    assert request.results_wanted == 50
    assert request.hours_old == 72


async def test_naukri_only_searches_india() -> None:
    scraper = Recorder(lambda _: JobSpyResponse(_records("naukri_pune.json")))
    query = _query(locations=["Pune", "London"], extras={COUNTRIES_EXTRA: "IN,GB"})
    result = await _source("naukri", scraper).discover(query, _ctx())
    assert [r.location for r in scraper.requests] == ["Pune"]
    assert result.status is DiscoveryStatus.OK
    (posting,) = result.postings
    assert posting.apply_route.portal is PortalKind.NAUKRI
    only_uk = _query(locations=["London"], extras={COUNTRIES_EXTRA: "GB"})
    empty = await _source("naukri", Recorder(lambda _: JobSpyResponse([]))).discover(
        only_uk, _ctx()
    )
    assert empty.status is DiscoveryStatus.ZERO_RESULTS
    assert "does not serve" in empty.detail


async def test_blocked_is_not_zero_results() -> None:
    blocked = Recorder(
        lambda _: JobSpyResponse([], error="response status code 403 (blocked: use a proxy)")
    )
    result = await _source("glassdoor", blocked).discover(_query(), _ctx())
    assert result.status is DiscoveryStatus.BLOCKED
    assert "blocked" in result.detail
    empty = Recorder(lambda _: JobSpyResponse([]))
    zero = await _source("glassdoor", empty).discover(_query(), _ctx())
    assert zero.status is DiscoveryStatus.ZERO_RESULTS
    assert zero.postings == []


async def test_errors_and_exceptions() -> None:
    failing = Recorder(lambda _: JobSpyResponse([], error="ConnectionError: timed out"))
    result = await _source("indeed", failing).discover(_query(), _ctx())
    assert result.status is DiscoveryStatus.ERROR

    def explode(_: JobSpyRequest) -> JobSpyResponse:
        raise RuntimeError("HTTP 429 Too Many Requests")

    result = await _source("indeed", Recorder(explode)).discover(_query(), _ctx())
    assert result.status is DiscoveryStatus.BLOCKED


async def test_partial_block_keeps_results() -> None:
    answers = iter(
        [JobSpyResponse([], error="HTTP 429"), JobSpyResponse(_records("indeed_pune.json"))]
    )
    scraper = Recorder(lambda _: next(answers))
    query = _query(locations=["Pune", "Hyderabad"])
    result = await _source("indeed", scraper).discover(query, _ctx())
    assert result.status is DiscoveryStatus.OK
    assert "blocked" in result.detail


async def test_kill_switch_stops_board_calls() -> None:
    policy = InMemoryPolicy()
    await policy.kill_switch.engage(member_id="asha", reason="stop", actor="member:asha")
    scraper = Recorder(lambda _: JobSpyResponse([]))
    with pytest.raises(KillSwitchEngaged):
        await _source("indeed", scraper).discover(_query(), _ctx(policy))
    assert scraper.requests == []


async def test_needs_keywords() -> None:
    scraper = Recorder(lambda _: JobSpyResponse([]))
    result = await _source("indeed", scraper).discover(
        SearchQuery(name="c", companies=["lever:acme"]), _ctx()
    )
    assert result.status is DiscoveryStatus.ZERO_RESULTS
    assert scraper.requests == []


def test_linkedin_and_unknown_boards_are_refused() -> None:
    with pytest.raises(ValueError, match="linkedin_search"):
        JobSpyBoardSource("linkedin")
    with pytest.raises(ValueError, match="unsupported"):
        JobSpyBoardSource("monster")


def test_live_scraper_never_passes_proxies() -> None:
    source = inspect.getsource(jobspy_boards.run_jobspy)
    assert "proxies" not in source.split('"""', 2)[-1]
    assert "proxies" not in inspect.signature(JobSpyBoardSource).parameters


def test_default_sites_follow_country_packs() -> None:
    # Naukri is never read through JobSpy by default (its signed internal API); the
    # member's own browser searches it (naukri_search).
    assert default_sites(["IN"]) == ["indeed", "google"]
    assert "zip_recruiter" in default_sites(["US"])
    assert default_sites(["ZZ"]) == ["indeed", "google"]
    assert default_sites([]) == ["indeed", "google"]


@pytest.mark.parametrize(
    ("message", "blocked"),
    [
        ("response status code 403 (blocked: use a proxy)", True),
        ("HTTP 429", True),
        ("unexpected page with no jobs (blocked?)", True),
        ("ConnectionError: timed out", False),
        ("location 'X' not found", False),
    ],
)
def test_is_blocked_message(message: str, blocked: bool) -> None:
    assert is_blocked_message(message) is blocked
