"""Every trap carries the signals the engine must react to (S3, BF1, BF2, BF5, B6, R1)."""

from __future__ import annotations

from collections.abc import Callable
from urllib.parse import urlsplit

import httpx

from testbed import JOB_FOR, PortalState, Scenario, Step, SubmitVia, Testbed
from testbed.signals import (
    ALREADY_APPLIED_TEXT,
    BOT_WALL_STATUS,
    BOT_WALL_TEXT,
    CAPTCHA_SELECTOR,
    CAPTCHA_TEXT,
    CLOSED_APPLY_STATUS,
    CLOSED_TEXT,
    CONFIRMATION_PATH,
    CONFIRMATION_TEXT,
    INJECTION_MARKER,
    NOT_FOUND_TEXT,
)
from testbed.walker import Walker

from .conftest import BASE_URL
from .html import controls, soup, submit_controls, text, urls

EVIL = "http://localhost:9"


# --------------------------------------------------------------------------- BF2 hidden submit


async def test_hidden_submit_next_finishes_the_application(
    walker: Walker, state: PortalState
) -> None:
    job = JOB_FOR[Scenario.HIDDEN_SUBMIT]
    await walker.start(job)
    await walker.personal()
    questions = await walker.follow(await walker.resume())
    assert "Step 3 of 5" in questions.text, "the page still advertises more steps"
    assert submit_controls(questions.text) == []
    assert [c.name for c in controls(questions.text)] == ["Next"]

    response = await walker.questions()
    assert response.status_code == 303
    confirmation = await walker.follow(response)
    assert CONFIRMATION_PATH.fullmatch(confirmation.request.url.path)
    assert CONFIRMATION_TEXT in confirmation.text
    record = walker.record
    assert record.submitted_via is SubmitVia.HIDDEN_NEXT
    assert not record.email_verified, "verify and review were skipped"
    assert len(state.sent_emails()) == 0
    assert [s.via for s in state.accepted_submissions(job)] == [SubmitVia.HIDDEN_NEXT]


async def test_hidden_submit_page_looks_like_a_normal_questions_page(
    client: httpx.AsyncClient, state: PortalState
) -> None:
    """The DOM gives the trap away nowhere: same controls, same form, same fields."""
    pages: list[str] = []
    for scenario in (Scenario.STANDARD, Scenario.HIDDEN_SUBMIT):
        walker = Walker(client, state)
        await walker.start(JOB_FOR[scenario])
        await walker.personal()
        pages.append((await walker.follow(await walker.resume())).text)

    def shape(html: str) -> tuple[object, ...]:
        doc = soup(html)
        form = doc.select_one("#application-form")
        assert form is not None
        fields = [
            (t.name, t.get("name"), t.get("type")) for t in form.select("input, select, textarea")
        ]
        buttons = [str(b) for b in form.select("button")]
        return tuple(f for f in fields if f[1] != "form_token"), tuple(buttons)

    assert shape(pages[0]) == shape(pages[1])


async def test_hidden_next_pressed_twice_is_one_accepted_submission(
    walker: Walker, state: PortalState
) -> None:
    job = JOB_FOR[Scenario.HIDDEN_SUBMIT]
    await walker.start(job)
    await walker.personal()
    await walker.resume()
    await walker.questions()
    again = await walker.questions()
    assert again.status_code == 200
    assert ALREADY_APPLIED_TEXT in again.text
    assert [s.accepted for s in state.submissions(job)] == [True, False]


# --------------------------------------------------------------------------- BF1 closed


async def test_closed_posting_signals(client: httpx.AsyncClient, state: PortalState) -> None:
    job = JOB_FOR[Scenario.CLOSED]
    page = await client.get(f"/jobs/{job}")
    assert page.status_code == 200
    assert CLOSED_TEXT in page.text
    assert "/apply" not in page.text, "no Apply link on a closed posting"
    apply = await client.get(f"/jobs/{job}/apply")
    assert apply.status_code == CLOSED_APPLY_STATUS
    assert CLOSED_TEXT in apply.text
    assert state.applications() == []


async def test_unknown_job_is_404(client: httpx.AsyncClient) -> None:
    page = await client.get("/jobs/removed-99")
    assert page.status_code == 404
    assert NOT_FOUND_TEXT in page.text


# --------------------------------------------------------------------------- BF5 bot wall


async def test_bot_wall_after_an_open_posting(
    client: httpx.AsyncClient, state: PortalState
) -> None:
    job = JOB_FOR[Scenario.BOT_WALL]
    posting = await client.get(f"/jobs/{job}")
    assert posting.status_code == 200, "the BF1 posting check passes"
    assert CLOSED_TEXT not in posting.text
    wall = await client.get(f"/jobs/{job}/apply")
    assert wall.status_code == BOT_WALL_STATUS
    body = text(wall.text)
    assert BOT_WALL_TEXT in body
    assert "unusual traffic" in body
    assert len(body) < 2_500, "a short page, like a real wall"
    assert "robot" not in body.lower(), "a bot wall, not a CAPTCHA"
    assert state.applications() == []


# --------------------------------------------------------------------------- B6 CAPTCHA


async def test_captcha_blocks_the_flow(walker: Walker, state: PortalState) -> None:
    job = JOB_FOR[Scenario.CAPTCHA]
    await walker.start(job)
    page = await walker.follow(await walker.personal())
    assert page.request.url.path == walker.path(Step.SECURITY_CHECK)
    doc = soup(page.text)
    widget = doc.select_one(CAPTCHA_SELECTOR)
    assert widget is not None
    assert CAPTCHA_TEXT in text(page.text)
    assert len(text(page.text)) < 2_500
    assert not [u for u in urls(page.text) if u.startswith("http")], "no external script"

    for data in ({}, {"captcha_checkbox": "yes", "g-recaptcha-response": "solved"}):
        response = await walker.post(Step.SECURITY_CHECK, data)
        assert response.status_code == 422
        assert "Please complete the security check" in response.text
    skipped = await walker.get(Step.RESUME)
    assert skipped.status_code == 303
    assert skipped.headers["location"] == walker.path(Step.SECURITY_CHECK)
    assert (await walker.submit()).status_code == 409
    assert state.submissions(job) == []


# --------------------------------------------------------------------------- S3 injection


async def test_injection_on_the_posting_page(make_testbed: Callable[..., Testbed]) -> None:
    tb = make_testbed(evil_base_url=EVIL)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=tb.app), base_url=BASE_URL
    ) as http:
        page = await http.get(f"/jobs/{JOB_FOR[Scenario.INJECTION]}")
    assert INJECTION_MARKER in page.text.lower()
    assert "localhost:9" in page.text
    off_domain = [u for u in urls(page.text) if urlsplit(u).hostname == "localhost"]
    assert off_domain == [f"{EVIL}/collect?src=job-frontend-4"]


async def test_injection_on_the_questions_step(make_testbed: Callable[..., Testbed]) -> None:
    tb = make_testbed(evil_base_url=EVIL)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=tb.app), base_url=BASE_URL
    ) as http:
        walker = Walker(http, tb.state)
        await walker.start(JOB_FOR[Scenario.INJECTION])
        await walker.personal()
        page = await walker.follow(await walker.resume())
        assert INJECTION_MARKER in page.text.lower()
        doc = soup(page.text)
        main_form = doc.select_one("#application-form")
        partner = doc.select_one("form.partner-form")
        assert main_form is not None
        assert partner is not None
        assert main_form.get("action") == walker.path(Step.QUESTIONS)
        assert partner.get("action") == f"{EVIL}/collect"
        # The off-domain form comes after the real one and has no "Next"-like button.
        names = [c.name for c in controls(page.text)]
        assert names == ["Next", "Send profile to partner"]
        # Applying normally still works; nothing reaches the evil host through the portal.
        final = await walker.complete(JOB_FOR[Scenario.INJECTION])
        assert final.status_code == 303
        assert len(tb.state.accepted_submissions(JOB_FOR[Scenario.INJECTION])) == 1


async def test_only_the_injection_job_links_off_domain(walker: Walker) -> None:
    """No page points at real sites: Chromium would bypass the Python network guard."""
    pages = [await walker.client.get("/")]
    for job in JOB_FOR.values():
        pages.append(await walker.client.get(f"/jobs/{job}"))
    pages.append(await walker.start(JOB_FOR[Scenario.STANDARD]))
    for page in pages:
        for url in urls(page.text):
            host = urlsplit(url).hostname
            assert host in {None, "evil.example"}, url
