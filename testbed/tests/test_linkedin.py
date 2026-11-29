"""The LinkedIn-like fixture site (A1, A2, BF1, BF16, D1-D5, S1, S7)."""

from __future__ import annotations

from collections.abc import Callable

import httpx

from snoozehire.contracts.jobs import ApplyRouteKind
from testbed import PortalState, Testbed
from testbed.linkedin import FEED_POSTS, LINKEDIN_JOBS, PAGE_SIZE, create_linkedin_app, search_jobs
from testbed.signals import LINKEDIN_CLOSED_TEXT, LINKEDIN_WARNING_TEXT

from .conftest import BASE_URL
from .html import attr, soup, text


def _cards(html: str) -> list[str]:
    return [attr(card, "data-entity-urn") for card in soup(html).select("div.base-card")]


async def test_search_pages(client: httpx.AsyncClient) -> None:
    first = await client.get("/linkedin/jobs/search/", params={"keywords": "", "location": ""})
    assert first.status_code == 200
    assert _cards(first.text) == [job.urn for job in LINKEDIN_JOBS[:PAGE_SIZE]]
    assert f">{len(LINKEDIN_JOBS)}</span>" in first.text
    more = soup(first.text).select_one("a.infinite-scroller__show-more-button")
    assert more is not None
    assert attr(more, "href").endswith(f"start={PAGE_SIZE}")
    second = await client.get(attr(more, "href"))
    assert _cards(second.text) == [job.urn for job in LINKEDIN_JOBS[PAGE_SIZE:]]
    assert soup(second.text).select_one("a.infinite-scroller__show-more-button") is None


async def test_search_filters(client: httpx.AsyncClient) -> None:
    page = await client.get("/linkedin/jobs/search/?keywords=python&location=Pune")
    expected = search_jobs("python", "Pune")
    assert expected, "the fixture has Pune Python jobs"
    assert _cards(page.text) == [job.urn for job in expected]
    for job in expected:
        assert "pune" in job.location.lower()
    assert "Bangalore Urban" in (await client.get("/linkedin/jobs/search/?location=Karnataka")).text


async def test_zero_results_is_not_blocked(client: httpx.AsyncClient) -> None:
    page = await client.get("/linkedin/jobs/search/?keywords=cobol")
    assert page.status_code == 200
    assert "No matching jobs found." in page.text
    assert _cards(page.text) == []


async def test_blocked_search_redirects_to_the_authwall(
    client: httpx.AsyncClient, state: PortalState
) -> None:
    state.set_linkedin_blocked(True)
    response = await client.get("/linkedin/jobs/search/?keywords=python")
    assert response.status_code == 303
    assert response.headers["location"].startswith("/linkedin/authwall")
    wall = await client.get(response.headers["location"])
    assert wall.status_code == 200
    assert soup(wall.text).select_one("input[type=password]") is not None
    assert "Sign in to view more jobs" in wall.text
    state.set_linkedin_blocked(False)
    assert (await client.get("/linkedin/jobs/search/?keywords=python")).status_code == 200


async def test_job_view_apply_kinds(client: httpx.AsyncClient) -> None:
    offsite = await client.get("/linkedin/jobs/view/4100000001/")
    link = soup(offsite.text).select_one("a.jobs-apply-button")
    assert link is not None
    assert attr(link, "href") == f"{BASE_URL}/jobs/backend-1"
    assert attr(link, "data-apply-type") == "offsite"

    easy = await client.get("/linkedin/jobs/view/4100000002/")
    button = soup(easy.text).select_one("button.jobs-apply-button")
    assert button is not None
    assert attr(button, "data-apply-type") == "easy_apply"

    closed = await client.get("/linkedin/jobs/view/4100000012/")
    assert LINKEDIN_CLOSED_TEXT in closed.text
    assert soup(closed.text).select_one(".jobs-apply-button") is None

    assert (await client.get("/linkedin/jobs/view/999/")).status_code == 404


def test_job_apply_kinds_in_data() -> None:
    kinds = {job.job_id: job.apply_kind for job in LINKEDIN_JOBS}
    assert kinds["4100000001"] is ApplyRouteKind.EXTERNAL_PORTAL
    assert kinds["4100000002"] is ApplyRouteKind.LINKEDIN_EASY_APPLY
    assert kinds["4100000012"] is ApplyRouteKind.UNKNOWN
    assert len({job.job_id for job in LINKEDIN_JOBS}) == len(LINKEDIN_JOBS)


async def test_job_description_is_present_but_clamped(client: httpx.AsyncClient) -> None:
    page = await client.get("/linkedin/jobs/view/4100000001/")
    markup = soup(page.text).select_one(".show-more-less-html__markup--clamp-after-5")
    assert markup is not None
    assert "FastAPI" in markup.get_text()
    assert "Seniority level" in page.text


async def test_feed_posts(client: httpx.AsyncClient) -> None:
    page = await client.get("/linkedin/feed/")
    posts = soup(page.text).select("div.feed-shared-update-v2")
    assert [attr(p, "data-urn") for p in posts] == [post.urn for post in FEED_POSTS]
    body = text(page.text)
    assert f"Apply here: {BASE_URL}/jobs/backend-1" in body
    assert "{careers}" not in page.text
    assert 'href="mailto:careers@example.com"' in page.text
    # The expected labels live in Python only; the page never gives them away.
    for word in ("scam", "is_hiring", "route", "expected"):
        assert word not in page.text.lower()


def test_feed_labels_cover_every_route() -> None:
    routes = {post.route for post in FEED_POSTS}
    assert {
        ApplyRouteKind.EXTERNAL_PORTAL,
        ApplyRouteKind.EMAIL,
        ApplyRouteKind.LINKEDIN_DM,
        ApplyRouteKind.COMMENT,
        None,
    } <= routes
    assert [p.scam for p in FEED_POSTS].count(True) == 1
    emails = [p for p in FEED_POSTS if p.route is ApplyRouteKind.EMAIL]
    assert {p.email_matches_company for p in emails} == {True, False}
    for post in FEED_POSTS:
        assert post.is_hiring is (post.route is not None)
        if post.contact_email:
            assert post.contact_email in post.text


async def test_checkpoint_page(client: httpx.AsyncClient) -> None:
    page = await client.get("/linkedin/checkpoint/challenge/")
    assert page.status_code == 200
    assert LINKEDIN_WARNING_TEXT in page.text
    assert "temporarily restricted" in page.text


async def test_requests_are_counted(client: httpx.AsyncClient, state: PortalState) -> None:
    await client.get("/linkedin/jobs/search/")
    await client.get("/linkedin/jobs/search/?start=10")
    await client.get("/linkedin/jobs/view/4100000001/")
    await client.get("/linkedin/feed/")
    await client.get("/jobs/backend-1")
    assert state.linkedin_hits() == {
        "/linkedin/jobs/search/": 2,
        "/linkedin/jobs/view/4100000001/": 1,
        "/linkedin/feed/": 1,
    }


async def test_careers_base_url_setting(make_testbed: Callable[..., Testbed]) -> None:
    tb = make_testbed(careers_base_url="http://careers.example.test/")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=tb.app), base_url=BASE_URL
    ) as http:
        page = await http.get("/linkedin/jobs/view/4100000001/")
    assert 'href="http://careers.example.test/jobs/backend-1"' in page.text


async def test_not_mounted_when_disabled(make_testbed: Callable[..., Testbed]) -> None:
    tb = make_testbed(mount_linkedin=False)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=tb.app), base_url=BASE_URL
    ) as http:
        assert (await http.get("/linkedin/feed/")).status_code == 404


async def test_standalone_app_at_the_root(testbed: Testbed) -> None:
    app = create_linkedin_app(testbed.settings, testbed.state)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:8100"
    ) as http:
        page = await http.get("/jobs/search/")
        assert page.status_code == 200
        assert 'href="/jobs/view/4100000001/"' in page.text
        blocked_state = testbed.state
        blocked_state.set_linkedin_blocked(True)
        redirect = await http.get("/jobs/search/")
        assert redirect.headers["location"].startswith("/authwall")
