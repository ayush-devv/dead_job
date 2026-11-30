"""Console forms submitted by a real browser (SEC4).

The other console tests post through an HTTP client that sends no ``Origin`` header, so
they never saw what Chromium sends. Under ``Referrer-Policy: no-referrer`` Chromium sends
``Origin: null`` on every form post, the CSRF origin check refused it, and every setup
step (the resume upload first) answered "cross-site request refused". This test serves
the console on a real localhost port and submits the resume form from headless Chromium.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi import FastAPI
from playwright.async_api import Error as PlaywrightError
from playwright.async_api import async_playwright

from tests.console.conftest import LAPTOP_TOKEN, Env
from tests.console.graph_fake import serve_on_localhost

pytestmark = [pytest.mark.slow]

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "console"


async def test_resume_upload_from_a_real_browser(laptop_app: FastAPI, env: Env) -> None:
    with serve_on_localhost(laptop_app) as base:
        async with async_playwright() as pw:
            try:
                browser = await pw.chromium.launch(headless=True)
            except PlaywrightError as exc:
                pytest.skip(f"Chromium is not available: {exc.message.splitlines()[0]}")
            try:
                page = await browser.new_page()
                await page.goto(f"{base}/auth?token={LAPTOP_TOKEN}")
                await page.goto(f"{base}/setup/resume")
                await page.set_input_files(
                    "input[name=resume]", str(FIXTURES / "asha_test_resume.md")
                )
                async with page.expect_response(
                    lambda r: r.request.method == "POST" and r.url.endswith("/setup/resume")
                ) as posted:
                    await page.click("button:has-text('Upload and read it')")
                response = await posted.value
                origin = await response.request.header_value("origin")
                await page.wait_for_load_state()
                assert response.status == 303, await page.content()
                assert origin == base  # the real origin, not "null"
                assert page.url == f"{base}/setup/roles"
            finally:
                await browser.close()
    assert [name for _, name, _, _ in env.resumes.imports] == ["asha_test_resume.md"]
