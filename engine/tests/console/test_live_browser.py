"""The live view in a real browser (headless Chromium, software WebGL): the city loads
without a script error, Claude can be clicked for its card, and a waiting question can
be answered from a job card (the page posts to the Needs attention route with the CSRF
token, and the job continues). Without WebGL the page shows the jobs as a list."""

from __future__ import annotations

import asyncio
import dataclasses
import socket
import threading
import time
from collections.abc import Iterator

import pytest
import uvicorn
from playwright.async_api import async_playwright

from snoozehire.console.app import create_app
from snoozehire.console.settings import ConsoleSettings
from snoozehire.contracts.jobs import LifecycleState, ParkInfo, ParkReason
from snoozehire.live import LiveBoard
from tests.console.conftest import LAPTOP_TOKEN, Env, seed

pytestmark = pytest.mark.slow

_S = LifecycleState
_ARGS = ["--use-angle=swiftshader", "--enable-unsafe-swiftshader", "--ignore-gpu-blocklist"]


@pytest.fixture
def site(env: Env, laptop_settings: ConsoleSettings) -> Iterator[str]:
    working = seed(env.store, "asha", "Backend Engineer", "Globex Labs", state=_S.PREPARED)
    seed(
        env.store,
        "asha",
        "Data Engineer",
        "Northwind",
        state=_S.PREPARED,
        parked=ParkInfo(
            reason=ParkReason.NEEDS_ANSWER, detail="no saved answer for: Years of Go", step="fill"
        ),
    )
    seed(env.store, "asha", "SDE I", "Initech", state=_S.SUBMITTED)
    board = LiveBoard()
    board.publish("asha", working.id, "stage", "apply", "started")
    app = create_app(dataclasses.replace(env.deps, live=board), laptop_settings)
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(app, log_level="warning"))
    thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
    thread.start()
    deadline = time.monotonic() + 15
    while not server.started and time.monotonic() < deadline:
        time.sleep(0.05)
    assert server.started
    yield f"http://127.0.0.1:{port}"
    server.should_exit = True
    thread.join(10)


async def test_the_city_loads_and_its_cards_act(site: str, env: Env) -> None:
    errors: list[str] = []
    async with async_playwright() as p:
        browser = await p.chromium.launch(args=_ARGS)
        page = await browser.new_page(viewport={"width": 1280, "height": 760})
        page.on("pageerror", lambda e: errors.append(str(e)))
        await page.goto(f"{site}/auth?token={LAPTOP_TOKEN}")
        await page.goto(f"{site}/live?hour=12&debug=1")
        for _ in range(120):  # the models load in a few seconds
            status = await page.locator("#status").inner_text()
            if "Building" not in status and "Connecting" not in status:
                break
            await asyncio.sleep(0.25)
        if await page.locator("#fallback").is_visible():
            listed = await page.locator("#fallback-list li").all_inner_texts()
            assert any("Globex Labs" in item for item in listed)
            await browser.close()
            pytest.skip("no WebGL in this browser: the jobs list was shown instead")
        await asyncio.sleep(1.5)
        at = await page.evaluate("window.snoozehireLive.heroScreen()")
        await page.mouse.click(at["x"], at["y"])
        await page.wait_for_selector("#panel:not(.hidden)")
        assert await page.locator("#panel-title").inner_text() == "Claude"
        await page.keyboard.press("Escape")
        await page.click("#jobs")
        await page.locator(".panel-jobs button", has_text="Northwind").click()
        assert await page.locator("#panel-title").inner_text() == "Northwind"
        assert await page.locator(".panel-question").inner_text() == "Years of Go"
        await page.fill("#panel-answer-input", "2")
        await page.click(".panel-answer button[type=submit]")
        await page.wait_for_selector("#toast.good:not(.hidden)")
        toast = await page.locator("#toast").inner_text()
        await browser.close()
    assert errors == []
    assert "continued 1 job" in toast
    member, _job, _step, inputs = env.runner.resumed[0]
    assert member == "asha"
    assert inputs.get("answer") == "2"
