"""One discovery run end to end on fixtures (Stage 6 exit).

Four source kinds, cross-source dedup (X8), card pre-screening before opening jobs,
the shared LinkedIn budget (S1), screening and the kill switch (H7).
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator, Iterator
from dataclasses import dataclass
from datetime import timedelta
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest

from snoozehire.contracts.adapters import (
    CONTRACT_VERSION,
    DiscoveryResult,
    SearchQuery,
    SourceContext,
)
from snoozehire.contracts.config import SearchConfig, SnoozeHireConfig
from snoozehire.contracts.connectors import MailMessage
from snoozehire.contracts.errors import KillSwitchEngaged, ModulePaused
from snoozehire.contracts.jobs import (
    LifecycleState,
    ParkInfo,
    ParkReason,
    ScreenCode,
    ScreeningDecision,
    ScreeningReason,
    SourceKind,
)
from snoozehire.contracts.policy import BudgetKind, ModuleName, PauseReason
from snoozehire.contracts.resume import FactBank, Profile
from snoozehire.discovery import DiscoveryRunner, SourceRegistry
from snoozehire.discovery.factory import build_registry
from snoozehire.discovery.fetch import FetchedPage
from snoozehire.discovery.sources.ats_boards import AtsBoardSource
from snoozehire.discovery.sources.job_alerts import LINKEDIN_ALERT_SENDERS, JobAlertEmailSource
from snoozehire.discovery.sources.jobspy_boards import (
    JobSpyBoardSource,
    JobSpyRequest,
    JobSpyResponse,
)
from snoozehire.discovery.sources.linkedin_search import LinkedInSearchSource
from snoozehire.screening import Screener
from tests.contracts.fakes import InMemoryOpportunityStore, InMemoryPolicy
from tests.discovery.fakes import FakeMailbox
from tests.discovery.helpers import FIXTURES, NOW
from tests.discovery.localserver import Canned, FixtureFetcher, LocalServer, serve

LI = FIXTURES / "linkedin"
ATS = FIXTURES / "ats"


async def _no_sleep(seconds: float) -> None:
    del seconds


def _linkedin_answer(url: str) -> FetchedPage | None:
    parts = urlsplit(url)
    pages = {"Pune": "search_pune.html", "Hyderabad": "search_hyderabad.html"}
    jobs = {"4000000004": "job_4000000004.html", "4000000011": "job_closed.html"}
    if "/jobs/search" in parts.path:
        name = pages.get(parse_qs(parts.query).get("location", [""])[0])
    else:
        name = jobs.get(parts.path.rstrip("/").rsplit("/", 1)[-1])
    if name is None:
        return None
    return FetchedPage(url=url, status=200, html=(LI / name).read_text())


def _jobspy(request: JobSpyRequest) -> JobSpyResponse:
    files = {"indeed": "indeed_pune.json", "naukri": "naukri_pune.json"}
    name = files.get(request.site)
    if name is None:
        return JobSpyResponse([])
    rows: list[dict[str, object]] = json.loads((FIXTURES / "jobspy" / name).read_text())
    return JobSpyResponse(rows)


def _alert() -> MailMessage:
    return MailMessage(
        message_id="<alert-1@linkedin.example>",
        from_address=LINKEDIN_ALERT_SENDERS[0],
        subject="New jobs for you",
        received_at=NOW - timedelta(hours=6),
        html=(FIXTURES / "alerts" / "linkedin_alert.html").read_text(),
    )


SEARCHES = [
    SearchConfig(name="li", keywords=["backend engineer"], pages=2),
    SearchConfig(
        name="boards",
        source=SourceKind.JOBSPY,
        keywords=["backend engineer"],
        locations=["Pune"],
        pages=1,
    ),
    SearchConfig(name="alerts", source=SourceKind.JOB_ALERT_EMAIL, keywords=["linkedin alerts"]),
    SearchConfig(
        name="targets",
        source=SourceKind.ATS_BOARD_API,
        keywords=["backend engineer"],
        companies=["greenhouse:acme", "lever:globex=Globex Labs", "ashby:initech=Initech Software"],
    ),
]
ROUTES = {
    "/v1/boards/acme/jobs": Canned((ATS / "greenhouse_jobs.json").read_text()),
    "/v1/boards/acme": Canned((ATS / "greenhouse_board.json").read_text()),
    "/v0/postings/globex": Canned((ATS / "lever_postings.json").read_text()),
    "/posting-api/job-board/initech": Canned((ATS / "ashby_board.json").read_text()),
}


@dataclass
class World:
    """Everything one run needs, wired to fixtures."""

    config: SnoozeHireConfig
    registry: SourceRegistry
    fetcher: FixtureFetcher
    mailbox: FakeMailbox
    store: InMemoryOpportunityStore
    screener: Screener
    server: LocalServer

    def runner(self, policy: InMemoryPolicy) -> DiscoveryRunner:
        return DiscoveryRunner(
            registry=self.registry, store=self.store, policy=policy, screener=self.screener
        )


@pytest.fixture
def ats_server() -> Iterator[LocalServer]:
    with serve(LocalServer(routes=dict(ROUTES))) as server:
        yield server


@pytest.fixture
async def http() -> AsyncIterator[httpx.AsyncClient]:
    async with httpx.AsyncClient(timeout=5) as client:
        yield client


@pytest.fixture
def world(
    asha_config: SnoozeHireConfig,
    asha_profile: Profile,
    asha_fact_bank: FactBank,
    ats_server: LocalServer,
    http: httpx.AsyncClient,
) -> World:
    config = asha_config.model_copy(update={"searches": SEARCHES})
    fetcher = FixtureFetcher(_linkedin_answer)
    mailbox = FakeMailbox([_alert()])
    registry = SourceRegistry()
    registry.register(LinkedInSearchSource(fetcher, sleep=_no_sleep))
    for site in ("indeed", "naukri"):
        registry.register(JobSpyBoardSource(site, scraper=_jobspy, sleep=_no_sleep))
    registry.register(JobAlertEmailSource(mailbox))
    base = ats_server.base_url
    registry.register(
        AtsBoardSource(
            http, greenhouse_base=base, lever_base=base, ashby_base=base, sleep=_no_sleep
        )
    )
    screener = Screener(config, profile=asha_profile, fact_bank=asha_fact_bank)
    return World(
        config, registry, fetcher, mailbox, InMemoryOpportunityStore(), screener, ats_server
    )


async def test_stage6_run_pulls_four_kinds_dedups_and_respects_budget(world: World) -> None:
    policy = InMemoryPolicy(limits={BudgetKind.LINKEDIN_ACTIONS_PER_DAY: 3})
    report = await world.runner(policy).run(world.config, now=NOW)

    # Four kinds of source ran; blocked/zero results are reported per source.
    kinds = {run.source for run in report.sources}
    assert {
        "linkedin_search",
        "jobspy_indeed",
        "jobspy_naukri",
        "job_alert_email",
        "ats_board_api",
    } <= kinds
    # S1: 2 search pages + 1 job page = the budget of 3; the 4th page was refused.
    assert policy.used[("asha", BudgetKind.LINKEDIN_ACTIONS_PER_DAY, None)] == 3
    assert report.linkedin_actions == 2
    assert report.jd_pages_opened == 1
    assert report.deferred == 1
    assert len(world.fetcher.calls) == 3

    opps = await world.store.list_for_member("asha", limit=1000)
    by_title = {o.posting.title: o for o in opps}
    # X8: one opportunity for the job seen on LinkedIn search, the alert email, Indeed
    # (direct Greenhouse link) and the Greenhouse API.
    acme = by_title["Backend Engineer II"]
    assert {r.source for r in acme.posting.source_refs} == {
        SourceKind.LINKEDIN_SEARCH,
        SourceKind.JOB_ALERT_EMAIL,
        SourceKind.JOBSPY,
        SourceKind.ATS_BOARD_API,
    }
    assert acme.posting.requisition_id == "ACME-REQ-101"
    assert (
        sum(
            1
            for o in opps
            if o.posting.company == "Acme Careers Testbed"
            and o.posting.title == "Backend Engineer II"
        )
        == 1
    )
    assert acme.state is LifecycleState.SCREENED_ELIGIBLE
    # The alert's Globex job merged with the Indeed listing of the same job.
    globex = by_title["Python Developer"]
    assert {r.source for r in globex.posting.source_refs} == {
        SourceKind.JOBSPY,
        SourceKind.JOB_ALERT_EMAIL,
    }
    # Cards skipped on the card alone were stored with reasons, never opened.
    recruiter = by_title["Talent Acquisition Partner"]
    assert recruiter.state is LifecycleState.SCREENED_SKIPPED
    assert recruiter.screening is not None
    assert {r.code for r in recruiter.screening.reasons} >= {ScreenCode.ROLE_FAMILY}
    bengaluru = by_title["Software Engineer, Python"]
    assert bengaluru.screening is not None
    assert ScreenCode.LOCATION in {r.code for r in bengaluru.screening.reasons}
    opened = "https://www.linkedin.com/jobs/view/4000000002/"
    assert opened not in world.fetcher.calls
    # The opened card got its JD and was screened on it.
    hooli = by_title["Platform Engineer"]
    assert hooli.posting.description
    assert hooli.screening is not None
    assert ScreenCode.STACK_MATCH in {r.code for r in hooli.screening.reasons}
    # The deferred card (budget spent) was not stored half-known.
    assert "Full Stack Developer" not in by_title

    assert report.new == len(opps) == 10
    assert report.eligible == 4
    assert report.skipped == 6
    assert {o.posting.title for o in opps if o.state is LifecycleState.SCREENED_ELIGIBLE} == {
        "Backend Engineer II",
        "Python Developer",
        "Backend Engineer (Python)",
        "Software Engineer, Backend",
    }
    assert report.stopped is None
    assert report.finished_at is not None


async def test_each_new_eligible_job_is_announced_once(world: World) -> None:
    """The console's live view builds a shop for each new job that passed screening."""
    seen: list[tuple[str, str]] = []
    runner = DiscoveryRunner(
        registry=world.registry,
        store=world.store,
        policy=InMemoryPolicy(limits={BudgetKind.LINKEDIN_ACTIONS_PER_DAY: 3}),
        screener=world.screener,
        on_new=lambda member, opp_id: seen.append((member, opp_id)),
    )
    report = await runner.run(world.config, now=NOW)
    assert len(seen) == report.eligible
    eligible = await world.store.list_for_member("asha", states=[LifecycleState.SCREENED_ELIGIBLE])
    assert {opp_id for _, opp_id in seen} == {o.id for o in eligible}
    assert {member for member, _ in seen} == {"asha"}
    seen.clear()
    await runner.run(world.config, now=NOW)  # nothing new the second time
    assert seen == []


async def test_rerun_dedups_and_picks_up_deferred_cards(world: World) -> None:
    first_day = InMemoryPolicy(limits={BudgetKind.LINKEDIN_ACTIONS_PER_DAY: 3})
    await world.runner(first_day).run(world.config, now=NOW)
    before = await world.store.list_for_member("asha", limit=1000)
    next_day = InMemoryPolicy(limits={BudgetKind.LINKEDIN_ACTIONS_PER_DAY: 3})
    report = await world.runner(next_day).run(world.config, now=NOW + timedelta(days=1))
    after = await world.store.list_for_member("asha", limit=1000)
    assert report.new == 1  # only the card deferred yesterday
    assert report.closed == 1  # it no longer accepts applications
    assert len(after) == len(before) + 1
    closed = next(o for o in after if o.posting.title == "Full Stack Developer")
    assert closed.state is LifecycleState.SCREENED_CLOSED


async def test_kill_switch_runs_nothing(world: World) -> None:
    policy = InMemoryPolicy()
    await policy.kill_switch.engage(member_id=None, reason="stop all", actor="admin:ops")
    with pytest.raises(KillSwitchEngaged):
        await world.runner(policy).run(world.config, now=NOW)
    assert world.fetcher.calls == []
    assert world.mailbox.filters == []
    assert world.server.requests == []
    assert await world.store.list_for_member("asha") == []


async def test_paused_discovery_runs_nothing(world: World) -> None:
    policy = InMemoryPolicy()
    await policy.pause("asha", ModuleName.DISCOVERY, PauseReason.MANUAL)
    with pytest.raises(ModulePaused):
        await world.runner(policy).run(world.config, now=NOW)
    assert world.fetcher.calls == []


async def test_linkedin_warning_mid_run_stops_cleanly(world: World) -> None:
    world.fetcher.answer = lambda url: FetchedPage(
        url=url, status=200, html=(LI / "warning.html").read_text()
    )
    policy = InMemoryPolicy()
    report = await world.runner(policy).run(world.config, now=NOW)
    assert report.sources[0].status == "blocked"
    assert report.stopped is not None
    assert report.stopped.startswith("paused")
    assert len(world.fetcher.calls) == 1
    assert world.mailbox.filters == []  # nothing ran after the pause
    assert await policy.paused_reason("asha", ModuleName.APPLY) is PauseReason.LINKEDIN_WARNING


class Exploding:
    """A source whose library crashes."""

    name = "exploding"
    kind = SourceKind.COMPANY_PAGE
    contract_version = CONTRACT_VERSION

    async def discover(self, query: SearchQuery, ctx: SourceContext) -> DiscoveryResult:
        del query, ctx
        raise RuntimeError("library bug")


async def test_broken_or_missing_sources_do_not_stop_the_run(world: World) -> None:
    world.registry.register(Exploding())
    extra = [
        SearchConfig(name="company", source=SourceKind.COMPANY_PAGE, keywords=["sde"]),
        SearchConfig(name="manual", source=SourceKind.MANUAL_URL, keywords=["sde"]),
    ]
    config = world.config.model_copy(update={"searches": [*extra, *SEARCHES[2:3]]})
    report = await world.runner(InMemoryPolicy()).run(config, now=NOW)
    statuses = {run.source: run.status for run in report.sources}
    assert statuses["exploding"] == "error"
    assert statuses["manual_url"] == "not_configured"
    assert statuses["job_alert_email"] == "ok"
    assert report.new > 0


# --------------------------------------------------------------------------- factory


def test_factory_registers_only_configured_sources(
    asha_config: SnoozeHireConfig, http: httpx.AsyncClient
) -> None:
    config = asha_config.model_copy(update={"searches": SEARCHES})
    full = build_registry(
        config,
        linkedin_fetcher=FixtureFetcher(lambda _: None),
        mail=FakeMailbox(),
        http_client=http,
        jobspy_scraper=_jobspy,
    )
    assert full.names() == [
        "linkedin_search",
        "jobspy_indeed",
        "jobspy_google",
        "job_alert_email",
        "ats_board_api",
    ]
    bare = build_registry(config)
    assert bare.names() == ["jobspy_indeed", "jobspy_google"]
    none = build_registry(asha_config)
    assert none.names() == []
    alerts_only = asha_config.model_copy(update={"searches": SEARCHES[2:3]})
    with_fetcher = build_registry(
        alerts_only, linkedin_fetcher=FixtureFetcher(lambda _: None), mail=FakeMailbox()
    )
    assert with_fetcher.names() == ["linkedin_search", "job_alert_email"]
    picked = build_registry(
        config.model_copy(update={"searches": SEARCHES[1:2]}), jobspy_sites=["glassdoor"]
    )
    assert picked.names() == ["jobspy_glassdoor"]


async def test_a_skipped_job_seen_again_is_screened_on_the_current_rules(
    world: World, asha_profile: Profile, asha_fact_bank: FactBank
) -> None:
    """Seen live: a rule fix ("Pune Division" read as Pune) or a new target city only
    helped jobs found afterwards; those skipped before stayed skipped. A skipped job a
    search shows again is screened again: its page is opened once its card passes, and
    a job still skipped on its card is neither opened nor recorded again."""
    await world.runner(InMemoryPolicy()).run(world.config, now=NOW)
    opps = {o.posting.title: o for o in await world.store.list_for_member("asha", limit=1000)}
    bengaluru = opps["Software Engineer, Python"]
    assert bengaluru.state is LifecycleState.SCREENED_SKIPPED
    assert bengaluru.screening is not None
    assert ScreenCode.LOCATION in {r.code for r in bengaluru.screening.reasons}
    recruiter_screening = opps["Talent Acquisition Partner"].screening

    # The member adds Bengaluru to their cities.
    cities = [*world.config.locations.cities, "Bengaluru"]
    config = world.config.model_copy(
        update={"locations": world.config.locations.model_copy(update={"cities": cities})}
    )
    world.screener = Screener(config, profile=asha_profile, fact_bank=asha_fact_bank)
    page = (LI / "job_4000000001.html").read_text()
    served = world.fetcher.answer
    world.fetcher.answer = lambda url: (
        FetchedPage(url=url, status=200, html=page) if "/4000000003" in url else served(url)
    )
    await world.runner(InMemoryPolicy()).run(config, now=NOW + timedelta(hours=1))

    again = await world.store.get("asha", bengaluru.id)
    assert again is not None
    assert again.posting.description  # its page was read, and kept
    assert again.screening is not None
    assert ScreenCode.LOCATION not in {r.code for r in again.screening.reasons}
    assert sum("/4000000003" in url for url in world.fetcher.calls) == 1
    # Still skipped on its card: never opened, its screening untouched.
    assert not any("/4000000002" in url for url in world.fetcher.calls)
    recruiter = await world.store.get("asha", opps["Talent Acquisition Partner"].id)
    assert recruiter is not None
    assert recruiter.screening == recruiter_screening

    # Seen a third time: it has its description now, so nothing is opened again.
    await world.runner(InMemoryPolicy()).run(config, now=NOW + timedelta(hours=2))
    assert sum("/4000000003" in url for url in world.fetcher.calls) == 1


async def test_a_job_the_member_skipped_or_a_scam_is_never_screened_again(
    world: World, asha_profile: Profile, asha_fact_bank: FactBank
) -> None:
    """Only the screener's own skips are screened again. A job the member skipped keeps
    its (eligible) decision and stays skipped; a scam verdict stays, even when the rules
    would now pass the job. Neither is opened, announced or applied to."""
    seen: list[str] = []
    await world.runner(InMemoryPolicy()).run(world.config, now=NOW)
    opps = {o.posting.title: o for o in await world.store.list_for_member("asha", limit=1000)}
    member_skip = opps["Backend Engineer II"]
    assert member_skip.state is LifecycleState.SCREENED_ELIGIBLE
    await world.store.transition(
        "asha",
        member_skip.id,
        LifecycleState.SCREENED_SKIPPED,
        reason="skipped by the member",
        actor="member:asha",
    )
    scam = opps["Software Engineer, Python"]
    await world.store.record_screening(
        "asha",
        scam.id,
        ScreeningDecision(
            eligible=False,
            outcome=LifecycleState.SCREENED_SKIPPED,
            reasons=[ScreeningReason(code=ScreenCode.SCAM, detail="personal_domain_hr")],
        ),
    )
    # Bengaluru becomes a target city: the scam-skipped job would pass on its card now.
    cities = [*world.config.locations.cities, "Bengaluru"]
    config = world.config.model_copy(
        update={"locations": world.config.locations.model_copy(update={"cities": cities})}
    )
    runner = DiscoveryRunner(
        registry=world.registry,
        store=world.store,
        policy=InMemoryPolicy(),
        screener=Screener(config, profile=asha_profile, fact_bank=asha_fact_bank),
        on_new=lambda member, opp_id: seen.append(opp_id),
    )
    report = await runner.run(config, now=NOW + timedelta(hours=1))
    for opp_id in (member_skip.id, scam.id):
        after = await world.store.get("asha", opp_id)
        assert after is not None
        assert after.state is LifecycleState.SCREENED_SKIPPED
    assert member_skip.id not in seen
    assert scam.id not in seen
    assert report.rescreened == 0
    assert not any("/4000000003" in url for url in world.fetcher.calls)


async def test_a_job_parked_as_location_unknown_is_screened_again_once(world: World) -> None:
    """Seen live: jobs the screener parked as location unknown stayed parked after the
    rule that decides them was fixed, since only a job a search shows again was screened
    again. Each run screens them again on the stored posting; a decision that no longer
    parks is recorded and the park cleared. A park an apply run made is never touched."""
    await world.runner(InMemoryPolicy()).run(world.config, now=NOW)
    opps = {o.posting.title: o for o in await world.store.list_for_member("asha", limit=1000)}
    screener_park, run_park = opps["Backend Engineer II"], opps["Software Engineer, Python"]
    for opp, step in ((screener_park, "screening"), (run_park, "apply")):
        park = ParkInfo(reason=ParkReason.LOCATION_UNKNOWN, detail="location unknown", step=step)
        await world.store.record_screening(
            "asha",
            opp.id,
            ScreeningDecision(
                eligible=False,
                outcome=LifecycleState.SCREENED_SKIPPED,
                reasons=[ScreeningReason(code=ScreenCode.LOCATION_UNKNOWN, detail="unknown")],
                park=park,
            ),
        )
    report = await world.runner(InMemoryPolicy()).run(world.config, now=NOW + timedelta(hours=1))
    again = await world.store.get("asha", screener_park.id)
    assert again is not None
    assert again.state is LifecycleState.SCREENED_ELIGIBLE
    assert not again.is_parked
    assert report.rescreened >= 1
    untouched = await world.store.get("asha", run_park.id)
    assert untouched is not None
    assert untouched.state is LifecycleState.SCREENED_SKIPPED
    assert untouched.is_parked
