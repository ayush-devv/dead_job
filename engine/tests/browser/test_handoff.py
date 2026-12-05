"""BF5 handoff: in a visible window, a CAPTCHA or bot check is handed to the member (an
alert, then a short wait); the engine never solves it. Solved in time, the run goes on;
otherwise the job parks as before. Never in the background browser."""

from __future__ import annotations

import asyncio

import pytest

from snoozehire.browser import session as session_module
from snoozehire.contracts.connectors import Notification, NotificationKind, Priority
from snoozehire.contracts.errors import Blocked
from snoozehire.contracts.jobs import ParkReason
from tests.browser.conftest import Harness, browser_settings

pytestmark = pytest.mark.slow

SOLVED = "document.body.innerHTML = '<h1>Apply</h1><form><input id=\"name\"></form>'"


def _visible(wait: int) -> tuple[object, list[Notification]]:
    sent: list[Notification] = []

    async def notify(note: Notification) -> None:
        sent.append(note)

    return notify, sent


async def test_the_member_solves_the_check_in_the_window(harness: Harness) -> None:
    notify, sent = _visible(10)
    settings = browser_settings(headless=False, handoff_wait_seconds=10)
    deps = harness.deps(settings, notify=notify)
    session = await harness.open("pages/walls.html", deps=deps, goto=False)
    url = harness.site.url("pages/walls.html")

    waiting = asyncio.create_task(session.goto(url))
    for _ in range(50):  # the alert goes out first, then the engine waits
        if sent:
            break
        await asyncio.sleep(0.1)
    assert sent, "no alert"
    assert not waiting.done()
    await session.page.evaluate(SOLVED)  # the member solves it in the window
    await asyncio.wait_for(waiting, timeout=10)  # no park: the run goes on

    (note,) = sent
    assert note.kind is NotificationKind.ACTION_NEEDED
    assert note.priority is Priority.HIGH
    assert "Solve the check" in note.title
    assert any(e.action == "handoff" and e.outcome == "ok" for e in session.trace)


async def test_an_unsolved_check_parks_after_the_wait(harness: Harness) -> None:
    notify, sent = _visible(1)
    settings = browser_settings(headless=False, handoff_wait_seconds=1)
    deps = harness.deps(settings, notify=notify)
    with pytest.raises(Blocked) as info:
        await harness.open("pages/walls.html", deps=deps)
    assert info.value.reason is ParkReason.CAPTCHA
    assert len(sent) == 1


async def test_the_window_comes_on_screen_before_the_member_is_alerted(
    harness: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A headless member's fallback window waits out of the way: the handoff shows it
    first, so the alert points at a window the member can see."""
    steps: list[str] = []

    async def show(context: object, page: object) -> bool:
        steps.append("show")
        return True

    async def notify(note: Notification) -> None:
        steps.append("alert")

    monkeypatch.setattr(session_module, "show_window", show)
    deps = harness.deps(browser_settings(headless=False, handoff_wait_seconds=1), notify=notify)
    with pytest.raises(Blocked):
        await harness.open("pages/walls.html", deps=deps)
    assert steps == ["show", "alert"]


async def test_no_handoff_in_the_background_browser(harness: Harness) -> None:
    notify, sent = _visible(10)
    deps = harness.deps(browser_settings(headless=True, handoff_wait_seconds=10), notify=notify)
    with pytest.raises(Blocked):
        await harness.open("pages/walls.html", deps=deps)
    assert sent == []
