"""The visible fallback window of a headless member stays out of the way until a handoff
brings it on screen (snoozehire.browser.window). Fakes stand in for the CDP session."""

from __future__ import annotations

from typing import Any, cast

import pytest
from playwright.async_api import BrowserContext, Page
from playwright.async_api import Error as PlaywrightError

from snoozehire.browser import window as window_module
from snoozehire.browser.window import hide_window, open_background_page, show_window


class FakeBrowser:
    def __init__(self, bounds: dict[str, Any], *, fail: bool = False) -> None:
        self.bounds = dict(bounds)
        self.fail = fail
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.fronted = False

    def send(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        if self.fail:
            msg = "Browser window not found"
            raise PlaywrightError(msg)
        self.calls.append((method, params))
        if method == "Browser.getWindowForTarget":
            return {"windowId": 7, "bounds": dict(self.bounds)}
        if method == "Browser.setWindowBounds":
            self.bounds.update(params["bounds"])
        if method == "Target.createTarget":
            return {"targetId": "job-tab"}
        return {}


class FakeCdp:
    def __init__(self, browser: FakeBrowser, page: FakePage) -> None:
        self._browser = browser
        self._page = page
        self.detached = False

    async def send(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        if method == "Target.getTargetInfo":
            return {"targetInfo": {"targetId": self._page.target}}
        return self._browser.send(method, params)

    async def detach(self) -> None:
        self.detached = True


class FakePage:
    def __init__(self, browser: FakeBrowser, target: str = "blank") -> None:
        self._browser = browser
        self.target = target

    async def bring_to_front(self) -> None:
        self._browser.fronted = True


class FakeContext:
    def __init__(self, browser: FakeBrowser) -> None:
        self.browser = browser
        self.sessions: list[FakeCdp] = []

    async def new_cdp_session(self, page: FakePage) -> FakeCdp:
        cdp = FakeCdp(self.browser, page)
        self.sessions.append(cdp)
        return cdp


def _fakes(bounds: dict[str, Any], *, fail: bool = False) -> tuple[FakeBrowser, Any, Any]:
    browser = FakeBrowser(bounds, fail=fail)
    return browser, cast("BrowserContext", FakeContext(browser)), cast("Page", FakePage(browser))


ON_SCREEN = {"left": 0, "top": 33, "width": 1282, "height": 846, "windowState": "normal"}
HIDDEN = {"left": -1242, "top": 33, "width": 1282, "height": 846, "windowState": "minimized"}


def _sets(browser: FakeBrowser) -> list[dict[str, Any]]:
    return [p["bounds"] for m, p in browser.calls if m == "Browser.setWindowBounds"]


async def test_the_window_is_moved_off_the_display_and_minimized() -> None:
    browser, context, page = _fakes(ON_SCREEN)
    await hide_window(context, page)
    assert _sets(browser) == [{"left": -32000, "top": -32000}, {"windowState": "minimized"}]
    assert all(cdp.detached for cdp in context.sessions)


async def test_a_minimized_window_is_not_moved_again() -> None:
    """Moving a minimized window can bring it back on screen and take focus."""
    browser, context, page = _fakes(HIDDEN)
    await hide_window(context, page)
    assert _sets(browser) == []


async def test_a_handoff_brings_the_hidden_window_on_screen_and_shows_its_tab(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(window_module, "_RESTORE_POLL_S", 0)
    browser, context, page = _fakes(HIDDEN)
    assert await show_window(context, page)
    # Normal first (a minimized window takes no position), then on the display.
    assert _sets(browser) == [{"windowState": "normal"}, {"left": 80, "top": 80}]
    assert browser.fronted


async def test_a_window_already_on_screen_is_left_alone() -> None:
    """A member who runs the visible browser: their window is not moved."""
    browser, context, page = _fakes(ON_SCREEN)
    assert not await show_window(context, page)
    assert _sets(browser) == []
    assert not browser.fronted


async def test_a_window_shown_for_a_handoff_is_not_hidden_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Another job's new tab must not minimize the window the member is working in."""
    monkeypatch.setattr(window_module, "_RESTORE_POLL_S", 0)
    browser, context, page = _fakes(HIDDEN)
    assert await show_window(context, page)
    browser.calls.clear()
    await hide_window(context, page)
    assert _sets(browser) == []


async def test_a_window_cdp_cannot_reach_only_logs() -> None:
    _browser, context, page = _fakes(ON_SCREEN, fail=True)
    await hide_window(context, page)
    assert not await show_window(context, page)


class TabContext(FakeContext):
    def __init__(self, browser: FakeBrowser) -> None:
        super().__init__(browser)
        # Another job's popup opened at the same moment as the job's own tab.
        self.created = FakePage(browser, "job-tab")
        self.pages = [FakePage(browser), FakePage(browser, "popup"), self.created]
        self.plain: list[FakePage] = []

    async def new_page(self) -> FakePage:
        page = FakePage(self.browser)
        self.plain.append(page)
        return page


async def test_a_job_tab_opens_in_the_background() -> None:
    browser = FakeBrowser(HIDDEN)
    context = TabContext(browser)
    page = await open_background_page(cast("BrowserContext", context))
    assert page is context.created  # found by its target id, not the other job's popup
    assert browser.calls == [("Target.createTarget", {"url": "about:blank", "background": True})]


async def test_without_a_background_tab_an_ordinary_tab_opens() -> None:
    context = TabContext(FakeBrowser(HIDDEN, fail=True))
    page = await open_background_page(cast("BrowserContext", context))
    assert context.plain == [page]
