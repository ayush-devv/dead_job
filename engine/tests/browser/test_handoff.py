"""BF5 handoff, narrowed on 20 December 2026 (requirements §12): the member is never
called in to solve a CAPTCHA or bot check, in the visible window or the background
one. The job parks at once with no alert; the cool-down retries it later or skips it.
The engine never solves one (§5.3)."""

from __future__ import annotations

import time

import pytest

from snoozehire.browser import session as session_module
from snoozehire.browser.walls import WallKind
from snoozehire.contracts.connectors import Notification
from snoozehire.contracts.errors import Blocked
from snoozehire.contracts.jobs import ParkReason
from tests.browser.conftest import Harness, browser_settings

pytestmark = pytest.mark.slow


def _alerts() -> tuple[object, list[Notification]]:
    sent: list[Notification] = []

    async def notify(note: Notification) -> None:
        sent.append(note)

    return notify, sent


async def test_a_captcha_in_the_visible_window_parks_at_once_with_no_alert(
    harness: Harness,
) -> None:
    notify, sent = _alerts()
    settings = browser_settings(headless=False, handoff_wait_seconds=30)
    deps = harness.deps(settings, notify=notify)
    started = time.monotonic()
    with pytest.raises(Blocked) as info:
        await harness.open("pages/walls.html", deps=deps)
    assert info.value.reason is ParkReason.CAPTCHA
    assert sent == []  # the member is not called in
    assert time.monotonic() - started < 25  # no wait for the member


async def test_no_handoff_in_the_background_browser(harness: Harness) -> None:
    notify, sent = _alerts()
    deps = harness.deps(browser_settings(headless=True, handoff_wait_seconds=10), notify=notify)
    with pytest.raises(Blocked):
        await harness.open("pages/walls.html", deps=deps)
    assert sent == []


def test_only_a_sign_in_wall_is_ever_handed_to_the_member() -> None:
    assert frozenset({WallKind.SIGN_IN}) == session_module._HANDOFF_WALLS  # pyright: ignore[reportPrivateUsage]
