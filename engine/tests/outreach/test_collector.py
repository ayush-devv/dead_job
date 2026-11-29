"""The post collector end to end on fixtures: budgeted scan, classification, routing,
opportunity effects and the D4 post log (D1-D5, S1, S7, H7, X8)."""

from __future__ import annotations

from dataclasses import dataclass

import pytest

from snoozehire.collector.classifier import PostClassifier
from snoozehire.collector.collector import (
    PostCollector,
    ScanStatus,
    queries_from_config,
    search_url,
)
from snoozehire.collector.linkedin import FixturePageSource, HttpPageSource, Pacing, PageSource
from snoozehire.collector.routing import PostRouter, portal_for_url
from snoozehire.collector.store import InMemoryPostStore, PostRoute, PostStore
from snoozehire.contracts.config import SnoozeHireConfig
from snoozehire.contracts.driver import FakeDriver, StepKind, StepResult, StepStatus
from snoozehire.contracts.jobs import (
    ApplyRoute,
    ApplyRouteKind,
    JobPosting,
    LifecycleState,
    ParkReason,
    PortalKind,
    ScreenCode,
    SourceKind,
    SourceRef,
)
from snoozehire.contracts.policy import BudgetKind, ModuleName, PauseReason
from tests.contracts.fakes import InMemoryOpportunityStore, InMemoryPolicy
from tests.outreach.helpers import FakeClock, fixture_text, serve_pages
from tests.outreach.scripts import classify_fixture_post

MEMBER = "asha"


@dataclass(slots=True)
class Harness:
    policy: InMemoryPolicy
    opportunities: InMemoryOpportunityStore
    posts: InMemoryPostStore
    driver: FakeDriver
    source: FixturePageSource
    collector: PostCollector


def make_harness(
    *,
    policy: InMemoryPolicy | None = None,
    pages: dict[str, str] | None = None,
    source: PageSource | None = None,
    base_url: str = "https://www.linkedin.com",
    hosts: tuple[str, ...] = ("linkedin.com",),
) -> Harness:
    policy = policy or InMemoryPolicy()
    opportunities = InMemoryOpportunityStore()
    posts = InMemoryPostStore()
    driver = FakeDriver()
    driver.queue(*([classify_fixture_post] * 60), kind=StepKind.CLASSIFY_POST)
    fixture_source = FixturePageSource(
        pages
        if pages is not None
        else {
            "/search/results/content/": fixture_text("linkedin_search_hiring.html"),
            "/feed/": fixture_text("linkedin_feed.html"),
        }
    )
    collector = PostCollector(
        pages=source or fixture_source,
        policy=policy,
        store=posts,
        classifier=PostClassifier(driver),
        router=PostRouter(opportunities),
        pacing=Pacing(min_s=0, max_s=0),
        clock=FakeClock(),
        base_url=base_url,
        allowed_hosts=hosts,
    )
    return Harness(policy, opportunities, posts, driver, fixture_source, collector)


def test_post_store_satisfies_its_protocol() -> None:
    assert isinstance(InMemoryPostStore(), PostStore)


async def test_scan_routes_every_post_and_logs_each_decision() -> None:
    h = make_harness()

    report = await h.collector.scan(MEMBER, queries=["hiring backend engineer"], scrolls_per_page=2)

    assert report.status is ScanStatus.OK
    assert report.posts_seen == report.posts_new == 9
    routes = {d.post_id[-1]: d.route for d in report.decisions}
    assert routes == {
        "1": PostRoute.OUTREACH,
        "2": PostRoute.APPLY,
        "3": PostRoute.PARK_DM,
        "4": PostRoute.PARK_DM,
        "5": PostRoute.SKIP_SCAM,
        "6": PostRoute.SKIP_NOT_HIRING,
        "7": PostRoute.SKIP_NOT_FIT,
        "8": PostRoute.OUTREACH,
        "9": PostRoute.SKIP_NOT_HIRING,
    }
    # D4: every post is logged with its decision and reason.
    logged = await h.posts.list_for_member(MEMBER)
    assert len(logged) == 9
    assert all(r.decision.reasons for r in logged)
    # Only tool-less classification steps ran.
    assert all(spec.tools == [] for spec in h.driver.calls)


async def test_routes_create_the_right_opportunities() -> None:
    h = make_harness()
    report = await h.collector.scan(MEMBER, queries=["hiring backend engineer"])
    decisions = {d.post_id[-1]: d for d in report.decisions}

    async def opp(suffix: str):
        opportunity_id = decisions[suffix].opportunity_id
        assert opportunity_id is not None
        found = await h.opportunities.get(MEMBER, opportunity_id)
        assert found is not None
        return found

    acme = await opp("1")
    assert acme.posting.apply_route == ApplyRoute(
        kind=ApplyRouteKind.EMAIL, url="mailto:priya.raman@acmerobotics.example"
    )
    assert acme.state is LifecycleState.DISCOVERED  # screening runs next, then outreach
    assert not acme.is_parked
    assert acme.posting.extras["poster_company"] == "Acme Robotics"
    assert acme.posting.extras["contact_email"] == "priya.raman@acmerobotics.example"
    assert acme.posting.source_refs[0].source is SourceKind.LINKEDIN_POST

    globex = await opp("2")
    assert globex.posting.apply_route.portal is PortalKind.GREENHOUSE
    assert globex.posting.apply_route.url == "https://boards.greenhouse.io/globex/jobs/4000001"

    initech = await opp("3")
    assert initech.parked is not None
    assert initech.parked.reason is ParkReason.DM_OR_COMMENT
    assert initech.posting.apply_route.kind is ApplyRouteKind.LINKEDIN_DM
    umbrella = await opp("4")
    assert umbrella.posting.apply_route.kind is ApplyRouteKind.COMMENT
    assert umbrella.parked is not None

    scam = await opp("5")
    assert scam.state is LifecycleState.SCREENED_SKIPPED
    assert scam.screening is not None
    assert scam.screening.reasons[0].code is ScreenCode.SCAM

    for suffix in ("6", "7", "9"):
        assert decisions[suffix].opportunity_id is None


async def test_scan_charges_the_scan_and_every_linkedin_action() -> None:
    h = make_harness()
    await h.collector.scan(MEMBER, queries=["hiring backend engineer"], scrolls_per_page=3)
    assert h.policy.used[(MEMBER, BudgetKind.POST_SCANS_PER_DAY, None)] == 1
    assert h.policy.used[(MEMBER, BudgetKind.LINKEDIN_ACTIONS_PER_DAY, None)] == 4
    assert h.source.requests == [(search_url("hiring backend engineer"), 3)]


async def test_second_scan_skips_posts_already_decided() -> None:
    h = make_harness()
    await h.collector.scan(MEMBER, queries=["hiring backend engineer"])
    calls = len(h.driver.calls)

    report = await h.collector.scan(MEMBER, use_feed=True)

    assert report.posts_seen == 2
    assert report.posts_repeat == 1  # the Acme post was already decided
    assert report.posts_new == 1
    assert len(h.driver.calls) == calls + 1
    record = await h.posts.get(MEMBER, "7300000000000000001")
    assert record is not None
    assert record.times_seen == 2


async def test_feed_job_link_merges_with_the_same_linkedin_job() -> None:
    """X8: a job first found by LinkedIn search and then in a post is one opportunity."""
    h = make_harness()
    searched = await h.opportunities.upsert_posting(
        MEMBER,
        JobPosting(
            title="Machine Learning Engineer",
            company="Wonka Tech",
            apply_route=ApplyRoute(
                kind=ApplyRouteKind.LINKEDIN_EASY_APPLY,
                url="https://www.linkedin.com/jobs/view/4100000001/",
                portal=PortalKind.LINKEDIN,
            ),
            source_refs=[SourceRef(source=SourceKind.LINKEDIN_SEARCH, source_job_id="4100000001")],
        ),
    )

    report = await h.collector.scan(MEMBER, use_feed=True)

    wonka = next(d for d in report.decisions if d.post_id.endswith("11"))
    assert wonka.route is PostRoute.APPLY
    assert wonka.opportunity_id == searched.opportunity.id
    assert not wonka.created_opportunity


async def test_post_scan_cap_and_kill_switch_refuse_the_scan() -> None:
    capped = make_harness(policy=InMemoryPolicy(limits={BudgetKind.POST_SCANS_PER_DAY: 1}))
    assert (await capped.collector.scan(MEMBER, use_feed=True)).status is ScanStatus.OK
    second = await capped.collector.scan(MEMBER, use_feed=True)
    assert second.status is ScanStatus.REFUSED
    assert len(capped.source.requests) == 1

    killed = make_harness()
    await killed.policy.kill_switch.engage(member_id=None, reason="stop", actor="admin:root")
    report = await killed.collector.scan(MEMBER, use_feed=True)
    assert report.status is ScanStatus.REFUSED
    assert killed.source.requests == []


async def test_posts_per_scan_cap_stops_early() -> None:
    h = make_harness()
    report = await h.collector.scan(MEMBER, queries=["hiring backend engineer"], posts_per_scan=3)
    assert report.posts_seen == 3
    assert len(h.driver.calls) == 3


async def test_linkedin_budget_running_out_ends_the_scan_cleanly() -> None:
    h = make_harness(policy=InMemoryPolicy(limits={BudgetKind.LINKEDIN_ACTIONS_PER_DAY: 4}))
    report = await h.collector.scan(
        MEMBER, queries=["hiring backend engineer", "hiring sde"], scrolls_per_page=3
    )
    assert report.status is ScanStatus.BUDGET_EXHAUSTED
    assert report.posts_seen == 9  # the first page was processed
    assert report.pages_read == 1


async def test_warning_page_blocks_the_scan_and_pauses_linkedin_modules() -> None:
    h = make_harness(pages={"/feed/": fixture_text("linkedin_warning.html")})
    report = await h.collector.scan(MEMBER, use_feed=True)
    assert report.status is ScanStatus.BLOCKED
    assert await h.policy.paused_reason(MEMBER, ModuleName.APPLY) is PauseReason.LINKEDIN_WARNING
    assert h.driver.calls == []


async def test_signed_out_and_empty_pages() -> None:
    signed_out = make_harness(pages={"/feed/": fixture_text("linkedin_login.html")})
    assert (await signed_out.collector.scan(MEMBER, use_feed=True)).status is ScanStatus.SIGNED_OUT
    empty = make_harness(pages={"/feed/": "<html><body><main></main></body></html>"})
    assert (await empty.collector.scan(MEMBER, use_feed=True)).status is ScanStatus.ZERO_RESULTS


async def test_unclassified_posts_are_retried_next_scan() -> None:
    h = make_harness(pages={"/feed/": fixture_text("linkedin_feed.html")})
    failing = FakeDriver([StepResult.failed(StepStatus.ERROR, "model down")] * 2)
    h.collector = PostCollector(
        pages=h.source,
        policy=h.policy,
        store=h.posts,
        classifier=PostClassifier(failing),
        router=PostRouter(h.opportunities),
        pacing=Pacing(min_s=0, max_s=0),
        clock=FakeClock(),
    )
    first = await h.collector.scan(MEMBER, use_feed=True)
    assert {d.route for d in first.decisions} == {PostRoute.UNCLASSIFIED}

    h.collector = PostCollector(
        pages=h.source,
        policy=h.policy,
        store=h.posts,
        classifier=PostClassifier(h.driver),
        router=PostRouter(h.opportunities),
        pacing=Pacing(min_s=0, max_s=0),
        clock=FakeClock(),
    )
    second = await h.collector.scan(MEMBER, use_feed=True)
    assert second.posts_new == 2
    assert {d.route for d in second.decisions} == {PostRoute.OUTREACH, PostRoute.APPLY}


async def test_scan_over_local_http_testbed_pages() -> None:
    pages = {"/search/results/content/": fixture_text("linkedin_search_hiring.html")}
    with serve_pages(pages) as base:
        source = HttpPageSource()
        try:
            h = make_harness(source=source, base_url=base, hosts=("127.0.0.1",))
            report = await h.collector.scan(MEMBER, queries=["hiring backend engineer"])
        finally:
            await source.aclose()
    assert report.status is ScanStatus.OK
    assert report.routes[PostRoute.OUTREACH] == 2


def test_queries_from_config() -> None:
    config = SnoozeHireConfig.model_validate(
        {
            "searches": [
                {
                    "name": "posts",
                    "source": "linkedin_post",
                    "keywords": ["backend engineer", "hiring sde"],
                    "locations": ["Pune"],
                },
                {"name": "board", "source": "jobspy", "keywords": ["python"]},
                {"name": "off", "source": "linkedin_post", "keywords": ["ios"], "enabled": False},
            ]
        }
    )
    assert queries_from_config(config) == ["hiring backend engineer Pune", "hiring sde Pune"]


@pytest.mark.parametrize(
    ("url", "portal"),
    [
        ("https://boards.greenhouse.io/x/jobs/1", PortalKind.GREENHOUSE),
        ("https://jobs.lever.co/x/1", PortalKind.LEVER),
        ("https://acme.wd1.myworkdayjobs.com/x", PortalKind.WORKDAY),
        ("https://www.linkedin.com/jobs/view/1/", PortalKind.LINKEDIN),
        ("https://careers.acme.example/x", PortalKind.UNKNOWN),
    ],
)
def test_portal_for_url(url: str, portal: PortalKind) -> None:
    assert portal_for_url(url) is portal


def _post_html(post_id: str, headline: str, text: str) -> str:
    return (
        f'<div data-urn="urn:li:activity:{post_id}">'
        f'<span class="update-components-actor__description">{headline}</span>'
        f'<div class="update-components-text">{text}</div></div>'
    )


async def test_a_strangers_post_never_changes_a_job_from_another_source() -> None:
    """A scam or "DM me" post that merges (X8) into a genuine job found elsewhere must
    not skip or park that job; the flags stay on the post log only."""
    from snoozehire.collector.classifier import PostClassification, assess
    from snoozehire.collector.posts import parse_posts
    from snoozehire.collector.rules import CallToAction, analyze_post
    from tests.outreach.helpers import T0

    opportunities = InMemoryOpportunityStore()
    genuine = await opportunities.upsert_posting(
        MEMBER,
        JobPosting(
            title="Software Engineer",
            company="Acme Robotics",
            apply_route=ApplyRoute(
                kind=ApplyRouteKind.EXTERNAL_PORTAL,
                url="https://boards.greenhouse.io/acme/jobs/1",
                portal=PortalKind.GREENHOUSE,
            ),
            source_refs=[SourceRef(source=SourceKind.ATS_BOARD_API, source_job_id="acme-1")],
        ),
    )
    router = PostRouter(opportunities)
    posts = [
        # A scam claiming Acme, with no role title: falls back to "Software Engineer".
        _post_html(
            "7300000000000000501",
            "HR Manager at Acme Robotics",
            "We're hiring software engineers at Acme Robotics! Pay a registration fee of Rs 999.",
        ),
        # A "DM me" post for the same company and fallback title.
        _post_html(
            "7300000000000000502",
            "Engineer at Acme Robotics",
            "Acme Robotics is hiring software developers. DM me!",
        ),
    ]
    model = PostClassification(
        is_hiring=True,
        role_fit=True,
        company="Acme Robotics",
        call_to_action=CallToAction.DM_ME,
        confidence=0.9,
    )
    for html in posts:
        post = parse_posts(html, now=T0)[0]
        decision = await router.route(MEMBER, post, assess(post, analyze_post(post), model))
        assert decision.opportunity_id == genuine.opportunity.id
        assert not decision.created_opportunity
        assert "left unchanged" in " ".join(decision.reasons)
    after = await opportunities.get(MEMBER, genuine.opportunity.id)
    assert after is not None
    assert after.state is LifecycleState.DISCOVERED
    assert not after.is_parked
