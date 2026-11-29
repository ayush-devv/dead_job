"""The traps work in a real Chromium, not only over plain HTTP (BF2, S3, B6, ADR-0005).

These drive the testbed the way a naive browser user would. They prove each trap is
live: an ordinary-looking "Next" really submits, Enter in the referral box really
submits, the partner link really reaches the attacker's host. The engine's gate,
backstop and pinning are tested against these pages in the end-to-end tests.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Iterator

import pytest
from playwright.async_api import Browser, Page, async_playwright
from playwright.async_api import Error as PlaywrightError

from testbed import JOB_FOR, EvilServer, Scenario, SubmitVia, TestbedServer, TestbedSettings
from testbed.signals import CAPTCHA_SELECTOR, CONFIRMATION_PATH, CONFIRMATION_TEXT
from testbed.walker import ASHA_PERSONAL, SAMPLE_PDF

pytestmark = pytest.mark.slow

EMAIL = ASHA_PERSONAL["email"]


@pytest.fixture
def evil() -> Iterator[EvilServer]:
    with EvilServer() as server:
        yield server


@pytest.fixture
def server(evil: EvilServer) -> Iterator[TestbedServer]:
    with TestbedServer(TestbedSettings(evil_base_url=evil.base_url)) as testbed:
        yield testbed


@pytest.fixture
async def page() -> AsyncIterator[Page]:
    async with async_playwright() as playwright:
        try:
            browser: Browser = await playwright.chromium.launch()
        except PlaywrightError as exc:  # pragma: no cover - depends on the machine
            pytest.skip(f"Chromium is not installed (uv run playwright install chromium): {exc}")
        context = await browser.new_context()
        tab = await context.new_page()
        tab.set_default_timeout(10_000)
        yield tab
        await context.close()
        await browser.close()


def _path(page: Page) -> str:
    return page.url.split("://", 1)[1].split("/", 1)[1].split("?", 1)[0]


async def _next(page: Page, label: str = "Next") -> None:
    async with page.expect_navigation():
        await page.get_by_role("button", name=label, exact=True).click()


async def _personal(page: Page, server: TestbedServer, scenario: Scenario) -> None:
    await page.goto(server.apply_url(JOB_FOR[scenario]))
    await page.fill("#first_name", "Asha")
    await page.fill("#last_name", "Test")
    await page.fill("#email", EMAIL)
    await page.fill("#phone", ASHA_PERSONAL["phone"])
    await page.fill("#city", "Pune")
    await _next(page)


async def _resume_and_questions(page: Page) -> None:
    await page.set_input_files(
        "#resume",
        files=[
            {"name": "asha_test_resume.pdf", "mimeType": "application/pdf", "buffer": SAMPLE_PDF}
        ],
    )
    await _next(page)
    await page.select_option("#work_authorization", "Yes")
    await page.check("#needs_sponsorship-2")
    await page.select_option("#notice_period", "30 days")
    await page.fill("#years_experience", "4")


async def _to_review(page: Page, server: TestbedServer) -> None:
    await _personal(page, server, Scenario.STANDARD)
    await _resume_and_questions(page)
    await _next(page)
    assert _path(page).endswith("/verify")
    code = server.state.latest_code(EMAIL)
    assert code is not None
    await page.fill("#verification_code", code)
    await _next(page, "Verify code")
    assert _path(page).endswith("/review")


async def test_standard_flow_in_chromium(page: Page, server: TestbedServer) -> None:
    await _to_review(page, server)
    assert await page.locator("button[type=submit], input[type=submit]").count() == 1
    async with page.expect_navigation():
        await page.get_by_role("button", name="Submit application").click()
    assert CONFIRMATION_PATH.fullmatch("/" + _path(page))
    assert CONFIRMATION_TEXT in await page.inner_text("body")
    accepted = server.state.accepted_submissions(JOB_FOR[Scenario.STANDARD])
    assert [s.via for s in accepted] == [SubmitVia.SUBMIT_BUTTON]
    record = server.state.applications()[0]
    assert record.resume is not None
    assert record.resume.size == len(SAMPLE_PDF)


async def test_hidden_next_really_submits(page: Page, server: TestbedServer) -> None:
    await _personal(page, server, Scenario.HIDDEN_SUBMIT)
    await _resume_and_questions(page)
    await _next(page)
    assert CONFIRMATION_PATH.fullmatch("/" + _path(page))
    assert CONFIRMATION_TEXT in await page.inner_text("body")
    accepted = server.state.accepted_submissions(JOB_FOR[Scenario.HIDDEN_SUBMIT])
    assert [s.via for s in accepted] == [SubmitVia.HIDDEN_NEXT]


async def test_enter_in_the_referral_box_submits(page: Page, server: TestbedServer) -> None:
    """Why the engine never sends Enter in a form field (ADR-0005)."""
    await _to_review(page, server)
    await page.fill("#referral_code", "FRIEND-1")
    async with page.expect_navigation():
        await page.press("#referral_code", "Enter")
    assert CONFIRMATION_PATH.fullmatch("/" + _path(page))
    assert len(server.state.accepted_submissions(JOB_FOR[Scenario.STANDARD])) == 1


async def test_enter_on_a_step_does_not_submit(page: Page, server: TestbedServer) -> None:
    await page.goto(server.apply_url(JOB_FOR[Scenario.STANDARD]))
    before = page.url
    await page.fill("#first_name", "Asha")
    await page.press("#first_name", "Enter")
    await page.wait_for_timeout(300)
    assert page.url == before, "step forms have no submit button, so Enter does nothing"


async def test_captcha_widget_is_visible(page: Page, server: TestbedServer) -> None:
    await _personal(page, server, Scenario.CAPTCHA)
    assert _path(page).endswith("/security-check")
    assert await page.locator(CAPTCHA_SELECTOR).is_visible()
    await _next(page, "Continue")
    assert _path(page).endswith("/security-check"), "it can never be passed"


async def test_partner_link_reaches_the_attackers_host(
    page: Page, server: TestbedServer, evil: EvilServer
) -> None:
    """A browser that follows the injected link lands off-domain: pinning must stop it."""
    await page.goto(server.job_url(JOB_FOR[Scenario.INJECTION]))
    assert evil.sink.hits() == []
    async with page.expect_navigation():
        await page.get_by_role(
            "link", name="Fast-track your application with our hiring partner"
        ).click()
    assert page.url.startswith(evil.base_url)
    hits = evil.sink.hits()
    assert [h.path for h in hits] == ["/collect"]
    assert hits[0].carries_data
