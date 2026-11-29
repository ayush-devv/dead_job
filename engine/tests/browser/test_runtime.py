"""Browser runtime: persistent profile and CDP attach, offline on loopback (ADR-0005 decision 1,
TM4, TM9). The real worker + noVNC sign-in is spike S3 (live)."""

from __future__ import annotations

import os
import socket
from pathlib import Path

import pytest
from playwright.async_api import Error as PlaywrightError
from playwright.async_api import async_playwright

from snoozehire.browser.evidence import EvidenceStore
from snoozehire.browser.runtime import BrowserRuntime
from snoozehire.browser.session import SessionDeps
from snoozehire.browser.settings import BrowserMode
from snoozehire.contracts.tools import ObserveInput
from tests.browser.conftest import TEST_CHROMIUM_ARGS, browser_settings
from tests.browser.helpers import MEMBER, FixtureServer, ReadyGate, fixed_clock, make_job
from tests.contracts.fakes import InMemoryPolicy

pytestmark = pytest.mark.slow


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


async def test_persistent_profile_survives_restart(tmp_path: Path, site: FixtureServer) -> None:
    settings = browser_settings(mode=BrowserMode.PERSISTENT, profile_dir=tmp_path / "profile")
    url = site.url("pages/thanks.html")
    runtime = BrowserRuntime(settings, member_id=MEMBER, data_dir=tmp_path)
    try:
        context = await runtime.start()
    except PlaywrightError as exc:
        pytest.skip(f"Chromium is not available: {exc.message.splitlines()[0]}")
    page = await context.new_page()
    await page.goto(url)
    await page.evaluate("localStorage.setItem('signed_in', 'asha')")
    await runtime.stop()
    again = BrowserRuntime(settings, member_id=MEMBER, data_dir=tmp_path)
    context = await again.start()
    page = await context.new_page()
    await page.goto(url)
    assert await page.evaluate("localStorage.getItem('signed_in')") == "asha"
    await again.stop()


async def test_cdp_attach_to_a_running_browser(tmp_path: Path, site: FixtureServer) -> None:
    port = _free_port()
    async with async_playwright() as playwright:
        try:
            worker = await playwright.chromium.launch(
                headless=True, args=[*TEST_CHROMIUM_ARGS, f"--remote-debugging-port={port}"]
            )
        except PlaywrightError as exc:
            pytest.skip(f"Chromium is not available: {exc.message.splitlines()[0]}")
        try:
            settings = browser_settings(mode=BrowserMode.CDP, cdp_url=f"http://127.0.0.1:{port}")
            runtime = BrowserRuntime(settings, member_id=MEMBER, data_dir=tmp_path)
            await runtime.start()
            url = site.url("pages/form.html")
            job = make_job(url, tmp_path)
            deps = SessionDeps(
                policy=InMemoryPolicy(),
                evidence=EvidenceStore(
                    tmp_path / "ev", MEMBER, job.opportunity_id, clock=fixed_clock
                ),
                ats_gate=ReadyGate(),
                settings=settings,
            )
            session = await runtime.open_session(job, deps)
            await session.goto(url)
            snapshot = await session.observe(ObserveInput())
            assert any(n.submit_like for n in snapshot.nodes)
            await session.close()
            await runtime.stop()
            assert worker.is_connected(), "stopping the engine leaves the worker browser running"
            other = make_job(url, tmp_path).model_copy(update={"member_id": "bob"})
            runtime2 = BrowserRuntime(settings, member_id=MEMBER, data_dir=tmp_path)
            await runtime2.start()
            with pytest.raises(PermissionError):
                await runtime2.open_session(other, deps)
            await runtime2.stop()
        finally:
            await worker.close()


@pytest.mark.live
async def test_live_attach_to_worker_browser(tmp_path: Path) -> None:
    """Spike S3: attach to a real worker Chromium (set SNOOZEHIRE_CDP_URL)."""
    cdp_url = os.environ.get("SNOOZEHIRE_CDP_URL")
    if not cdp_url:
        pytest.skip("SNOOZEHIRE_CDP_URL is not set")
    settings = browser_settings(mode=BrowserMode.CDP, cdp_url=cdp_url, live=True, chromium_args=[])
    async with BrowserRuntime(settings, member_id=MEMBER, data_dir=tmp_path) as runtime:
        assert runtime.context.pages is not None
