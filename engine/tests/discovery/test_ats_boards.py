"""Public ATS board APIs (BF22): Greenhouse, Lever, Ashby over local HTTP and mocks."""

from __future__ import annotations

from collections.abc import AsyncIterator

import httpx
import pytest

from snoozehire.contracts.adapters import DiscoveryStatus, SearchQuery, SourceContext
from snoozehire.contracts.errors import ModulePaused
from snoozehire.contracts.jobs import (
    PortalKind,
    SalaryInterval,
    SalarySource,
    SourceKind,
    WorkMode,
)
from snoozehire.contracts.policy import ModuleName, PauseReason
from snoozehire.discovery.sources.ats_boards import AtsBoardSource, AtsProvider, parse_board_spec
from tests.contracts.fakes import InMemoryPolicy
from tests.discovery.helpers import FIXTURES, NOW
from tests.discovery.localserver import Canned, LocalServer, serve

ATS = FIXTURES / "ats"


def _canned(name: str) -> Canned:
    return Canned((ATS / name).read_text(encoding="utf-8"))


ROUTES = {
    "/v1/boards/acme/jobs": _canned("greenhouse_jobs.json"),
    "/v1/boards/acme": _canned("greenhouse_board.json"),
    "/v0/postings/globex": _canned("lever_postings.json"),
    "/posting-api/job-board/initech": _canned("ashby_board.json"),
    "/v0/postings/blocked": Canned("{}", status=429),
    "/v0/postings/broken": Canned("not json", status=200),
    "/v0/postings/down": Canned("{}", status=503),
}


async def _no_sleep(seconds: float) -> None:
    del seconds


@pytest.fixture
async def client() -> AsyncIterator[httpx.AsyncClient]:
    async with httpx.AsyncClient(timeout=5) as http:
        yield http


def _source(client: httpx.AsyncClient, base: str) -> AtsBoardSource:
    return AtsBoardSource(
        client, greenhouse_base=base, lever_base=base, ashby_base=base, sleep=_no_sleep
    )


def _ctx(policy: InMemoryPolicy | None = None) -> SourceContext:
    return SourceContext(member_id="asha", policy=policy or InMemoryPolicy(), now=NOW)


def _query(*companies: str, keywords: tuple[str, ...] = ("backend engineer",)) -> SearchQuery:
    return SearchQuery(name="targets", keywords=list(keywords), companies=list(companies))


# --------------------------------------------------------------------------- specs


@pytest.mark.parametrize(
    ("spec", "provider", "token", "company"),
    [
        ("greenhouse:acme", AtsProvider.GREENHOUSE, "acme", "Acme"),
        ("lever:globex-labs", AtsProvider.LEVER, "globex-labs", "Globex Labs"),
        ("ashby:initech=Initech Software", AtsProvider.ASHBY, "initech", "Initech Software"),
        ("https://boards.greenhouse.io/acme", AtsProvider.GREENHOUSE, "acme", "Acme"),
        ("https://job-boards.greenhouse.io/acme/jobs/1", AtsProvider.GREENHOUSE, "acme", "Acme"),
        ("https://jobs.lever.co/globex", AtsProvider.LEVER, "globex", "Globex"),
        ("https://jobs.ashbyhq.com/initech", AtsProvider.ASHBY, "initech", "Initech"),
    ],
)
def test_parse_board_spec(spec: str, provider: AtsProvider, token: str, company: str) -> None:
    parsed = parse_board_spec(spec)
    assert parsed is not None
    assert (parsed.provider, parsed.token, parsed.company) == (provider, token, company)


@pytest.mark.parametrize(
    "spec", ["acme", "workday:acme", "https://careers.example.com/acme", "lever:../etc", "lever:"]
)
def test_unsupported_specs(spec: str) -> None:
    assert parse_board_spec(spec) is None


# --------------------------------------------------------------------------- local HTTP


async def test_reads_all_three_boards_over_local_http(client: httpx.AsyncClient) -> None:
    with serve(LocalServer(routes=dict(ROUTES))) as server:
        source = _source(client, server.base_url)
        result = await source.discover(
            _query("greenhouse:acme", "lever:globex=Globex Labs", "ashby:initech=Initech Software"),
            _ctx(),
        )
    assert result.status is DiscoveryStatus.OK
    assert result.pages_fetched == 3
    titles = [p.title for p in result.postings]
    # Keyword filter: "Account Executive" and "Office Manager" are dropped.
    assert titles == [
        "Backend Engineer II",
        "Senior Backend Engineer",
        "Backend Engineer (Python)",
        "Software Engineer, Backend",
    ]
    greenhouse, remote, lever, ashby = result.postings
    assert greenhouse.company == "Acme Careers Testbed"  # from the board metadata
    assert greenhouse.requisition_id == "ACME-REQ-101"
    assert greenhouse.apply_route.portal is PortalKind.GREENHOUSE
    assert "FastAPI and PostgreSQL" in greenhouse.description
    assert "<li>" not in greenhouse.description
    assert greenhouse.salary is not None
    assert greenhouse.salary.currency == "INR"
    assert greenhouse.source_refs[0].source is SourceKind.ATS_BOARD_API
    assert greenhouse.source_refs[0].source_job_id == "greenhouse:acme:5550101"
    assert {loc.city for loc in greenhouse.locations} == {"Pune"}
    assert remote.work_mode is WorkMode.REMOTE
    assert remote.locations[0].country == "IN"
    assert lever.company == "Globex Labs"
    assert lever.work_mode is WorkMode.HYBRID
    assert [loc.city for loc in lever.locations] == ["Hyderabad", "Bengaluru"]
    assert "Kafka" in lever.description
    assert lever.salary is not None
    assert lever.salary.source is SalarySource.DIRECT
    assert lever.salary.interval is SalaryInterval.YEAR
    assert lever.employment_type == "Full-time"
    assert lever.posted_at is not None
    assert ashby.company == "Initech Software"
    assert ashby.work_mode is WorkMode.ONSITE
    assert [loc.city for loc in ashby.locations] == ["Gurugram", "Pune"]
    assert ashby.salary is not None
    assert ashby.salary.max_amount == 3_000_000
    assert ashby.apply_route.portal is PortalKind.ASHBY


async def test_no_keywords_keeps_every_job(client: httpx.AsyncClient) -> None:
    with serve(LocalServer(routes=dict(ROUTES))) as server:
        result = await _source(client, server.base_url).discover(
            _query("lever:globex", keywords=()), _ctx()
        )
    assert len(result.postings) == 2


async def test_blocked_errors_and_unknown_specs(client: httpx.AsyncClient) -> None:
    with serve(LocalServer(routes=dict(ROUTES))) as server:
        source = _source(client, server.base_url)
        blocked = await source.discover(_query("lever:blocked"), _ctx())
        errors = await source.discover(_query("lever:broken", "lever:down", "lever:nobody"), _ctx())
        unknown = await source.discover(_query("workday:acme"), _ctx())
        mixed = await source.discover(_query("lever:blocked", "lever:globex"), _ctx())
    assert blocked.status is DiscoveryStatus.BLOCKED
    assert "blocked" in blocked.detail
    assert errors.status is DiscoveryStatus.ERROR
    assert "HTTP 503" in errors.detail
    assert "404" in errors.detail
    assert unknown.status is DiscoveryStatus.ZERO_RESULTS
    assert "unsupported board spec" in unknown.detail
    assert mixed.status is DiscoveryStatus.OK
    assert len(mixed.postings) == 1


async def test_connection_failure_is_an_error() -> None:
    def refuse(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused", request=request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(refuse)) as http:
        result = await _source(http, "http://127.0.0.1:9").discover(_query("lever:globex"), _ctx())
    assert result.status is DiscoveryStatus.ERROR
    assert "ConnectError" in result.detail


async def test_greenhouse_name_falls_back_to_token() -> None:
    def answer(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/jobs"):
            return httpx.Response(200, text=(ATS / "greenhouse_jobs.json").read_text())
        return httpx.Response(500)

    async with httpx.AsyncClient(transport=httpx.MockTransport(answer)) as http:
        result = await _source(http, "http://127.0.0.1:9").discover(
            _query("greenhouse:acme"), _ctx()
        )
    assert {p.company for p in result.postings} == {"Acme"}


async def test_pause_stops_board_calls(client: httpx.AsyncClient) -> None:
    policy = InMemoryPolicy()
    await policy.pause("asha", ModuleName.DISCOVERY, PauseReason.MANUAL)
    server = LocalServer(routes=dict(ROUTES))
    with serve(server) as running, pytest.raises(ModulePaused):
        await _source(client, running.base_url).discover(_query("lever:globex"), _ctx(policy))
    assert server.requests == []
