"""Per-source daily request budgets (S1): every JobSpy board call and every public ATS
API request is charged, through the real policy layer, to that source's own counter
for the member's local day **before** it is made. Once a source's budget is spent, a
second run on the same day makes no request to it, other sources are unaffected, and
the next local day starts again."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator, Iterator
from pathlib import Path

import httpx
import pytest

from snoozehire.config import StaticConfigProvider
from snoozehire.contracts.config import CapsConfig, SearchConfig, SnoozeHireConfig
from snoozehire.contracts.jobs import SourceKind
from snoozehire.contracts.policy import BudgetKind
from snoozehire.contracts.resume import FactBank, Profile
from snoozehire.discovery import DiscoveryRunner, SourceRegistry
from snoozehire.discovery.runner import DiscoveryReport
from snoozehire.discovery.sources.ats_boards import AtsBoardSource
from snoozehire.discovery.sources.jobspy_boards import (
    JobSpyBoardSource,
    JobSpyRequest,
    JobSpyResponse,
)
from snoozehire.policy import SqlPolicyService
from snoozehire.screening import Screener
from snoozehire.store.db import Database
from tests.contracts.fakes import InMemoryOpportunityStore
from tests.core.conftest import MutableClock
from tests.discovery.helpers import FIXTURES, NOW
from tests.discovery.localserver import Canned, LocalServer, serve

ATS = FIXTURES / "ats"
ASHA = "asha"
B = BudgetKind.SOURCE_REQUESTS_PER_DAY


async def _no_sleep(seconds: float) -> None:
    del seconds


class Scraper:
    """A fixture JobSpy scraper that counts the calls per board."""

    def __init__(self) -> None:
        self.calls: list[str] = []

    def __call__(self, request: JobSpyRequest) -> JobSpyResponse:
        self.calls.append(request.site)
        name = {"indeed": "indeed_pune.json", "naukri": "naukri_pune.json"}[request.site]
        rows: list[dict[str, object]] = json.loads((FIXTURES / "jobspy" / name).read_text())
        return JobSpyResponse(rows)


@pytest.fixture
async def db(sqlite_path: Path) -> AsyncIterator[Database]:
    database = Database.for_sqlite_file(sqlite_path)
    await database.create_all()
    yield database
    await database.dispose()


@pytest.fixture
def clock() -> MutableClock:
    return MutableClock(NOW)  # 17:30 in Asia/Kolkata


@pytest.fixture
def ats_server() -> Iterator[LocalServer]:
    routes = {
        "/v1/boards/acme/jobs": Canned((ATS / "greenhouse_jobs.json").read_text()),
        "/v1/boards/acme": Canned((ATS / "greenhouse_board.json").read_text()),
        "/v0/postings/globex": Canned((ATS / "lever_postings.json").read_text()),
        "/posting-api/job-board/initech": Canned((ATS / "ashby_board.json").read_text()),
    }
    with serve(LocalServer(routes=routes)) as server:
        yield server


@pytest.fixture
async def http() -> AsyncIterator[httpx.AsyncClient]:
    async with httpx.AsyncClient(timeout=5) as client:
        yield client


def _config(base: SnoozeHireConfig, search: SearchConfig, caps: CapsConfig) -> SnoozeHireConfig:
    return base.model_copy(update={"searches": [search], "caps": caps})


def _runner(
    registry: SourceRegistry, policy: SqlPolicyService, screener: Screener
) -> DiscoveryRunner:
    return DiscoveryRunner(
        registry=registry, store=InMemoryOpportunityStore(), policy=policy, screener=screener
    )


def _status(report: DiscoveryReport, source: str) -> str:
    return next(run.status for run in report.sources if run.source == source)


async def _used(policy: SqlPolicyService, source: str) -> float:
    rows = await policy.budget_status(ASHA)
    return sum(r.used for r in rows if r.kind is B and r.subject == source)


async def test_second_jobspy_run_on_the_same_day_is_refused_per_board(
    db: Database,
    clock: MutableClock,
    asha_config: SnoozeHireConfig,
    asha_profile: Profile,
    asha_fact_bank: FactBank,
) -> None:
    """Naukri's budget is 2 calls a day; one run plans 2 calls. The second run that day
    makes no Naukri call at all, while Indeed (its own, larger budget) still runs."""
    search = SearchConfig(
        name="boards",
        source=SourceKind.JOBSPY,
        keywords=["backend engineer", "python"],
        locations=["Pune"],
        pages=1,
    )
    caps = CapsConfig(source_requests_per_day=2, source_request_limits={"JobSpy_Indeed": 10})
    config = _config(asha_config, search, caps)
    policy = SqlPolicyService(db, StaticConfigProvider([config]), clock=clock)
    scraper = Scraper()
    registry = SourceRegistry()
    for site in ("naukri", "indeed"):
        registry.register(JobSpyBoardSource(site, scraper=scraper, sleep=_no_sleep))
    screener = Screener(config, profile=asha_profile, fact_bank=asha_fact_bank)

    first = await _runner(registry, policy, screener).run(config, now=NOW)
    assert scraper.calls.count("naukri") == 2
    assert _status(first, "jobspy_naukri") == "ok"
    assert await _used(policy, "jobspy_naukri") == 2

    clock.advance(hours=2)  # still the same local day (19:30 IST)
    second = await _runner(registry, policy, screener).run(config, now=clock.now)
    assert scraper.calls.count("naukri") == 2  # no request reached the board
    assert _status(second, "jobspy_naukri") == "budget_exhausted"
    detail = next(r.detail for r in second.sources if r.source == "jobspy_naukri")
    assert "jobspy_naukri" in detail
    assert await _used(policy, "jobspy_naukri") == 2  # a refused charge charges nothing
    assert scraper.calls.count("indeed") == 4  # the other board has its own budget
    assert _status(second, "jobspy_indeed") == "ok"
    limits = {r.subject: r.limit for r in await policy.budget_status(ASHA) if r.kind is B}
    assert limits == {"jobspy_naukri": 2, "jobspy_indeed": 10}

    clock.advance(days=1)  # the member's next local day
    third = await _runner(registry, policy, screener).run(config, now=clock.now)
    assert scraper.calls.count("naukri") == 4
    assert _status(third, "jobspy_naukri") == "ok"


async def test_ats_api_requests_are_budgeted_per_provider(
    db: Database,
    clock: MutableClock,
    asha_config: SnoozeHireConfig,
    asha_profile: Profile,
    asha_fact_bank: FactBank,
    ats_server: LocalServer,
    http: httpx.AsyncClient,
) -> None:
    """Lever gets one request a day: the second run skips the Lever board without a
    request, still reads Ashby, and reports budget_exhausted. A Greenhouse board whose
    name lookup is refused keeps the jobs it already fetched."""
    search = SearchConfig(
        name="targets",
        source=SourceKind.ATS_BOARD_API,
        keywords=["backend engineer"],
        companies=["greenhouse:acme", "lever:globex=Globex Labs", "ashby:initech=Initech"],
    )
    caps = CapsConfig(source_request_limits={"ats_lever": 1, "ats_greenhouse": 1})
    config = _config(asha_config, search, caps)
    policy = SqlPolicyService(db, StaticConfigProvider([config]), clock=clock)
    base = ats_server.base_url
    registry = SourceRegistry()
    registry.register(
        AtsBoardSource(
            http, greenhouse_base=base, lever_base=base, ashby_base=base, sleep=_no_sleep
        )
    )
    screener = Screener(config, profile=asha_profile, fact_bank=asha_fact_bank)

    first = await _runner(registry, policy, screener).run(config, now=NOW)
    # Greenhouse: the jobs request used the one request; the name lookup was refused
    # (no request) and the jobs are kept under the token's name.
    assert "/v1/boards/acme/jobs?content=true" in ats_server.requests
    assert "/v1/boards/acme" not in ats_server.requests
    assert _status(first, "ats_board_api") == "budget_exhausted"
    assert first.found >= 3
    assert await _used(policy, "ats_greenhouse") == 1
    assert await _used(policy, "ats_lever") == 1
    assert await _used(policy, "ats_ashby") == 1

    before = list(ats_server.requests)
    clock.advance(hours=1)
    second = await _runner(registry, policy, screener).run(config, now=clock.now)
    new = ats_server.requests[len(before) :]
    assert new == ["/posting-api/job-board/initech?includeCompensation=true"]  # Ashby only
    assert _status(second, "ats_board_api") == "budget_exhausted"
    assert await _used(policy, "ats_lever") == 1
    assert await _used(policy, "ats_ashby") == 2

    seen = len(ats_server.requests)
    clock.advance(days=1)  # the member's next local day: every provider may ask again
    third = await _runner(registry, policy, screener).run(config, now=clock.now)
    assert [r.split("?")[0] for r in ats_server.requests[seen:]] == [
        "/v1/boards/acme/jobs",
        "/v0/postings/globex",
        "/posting-api/job-board/initech",
    ]
    assert third.found == first.found


async def test_default_budgets_ship_low_for_boards_and_higher_for_ats_apis() -> None:
    """``[A]`` defaults (S1): 12 calls a day per JobSpy board, 200 per public ATS API;
    a member's own value for one source keeps the others' defaults."""
    caps = CapsConfig()
    assert caps.source_request_limit("jobspy_naukri") == 12
    assert caps.source_request_limit("ats_greenhouse") == 200
    custom = CapsConfig(source_request_limits={" JobSpy_Naukri ": 3})
    assert custom.source_request_limit("jobspy_naukri") == 3
    assert custom.source_request_limit("ats_lever") == 200
    with pytest.raises(ValueError, match="source_request_limits"):
        CapsConfig(source_request_limits={"jobspy_naukri": -1})
    with pytest.raises(ValueError, match="source names"):
        CapsConfig(source_request_limits={"  ": 5})
