"""The visible fallback window of a headless member stays out of the way (minimized,
placed off-screen, its tabs opened in the background) until a check needs the member;
then it comes on screen (:func:`show_window`). It is the standard, visible browser all
along: only the window is moved, never a disguise (BF5).

Seen on macOS (Chrome for Testing): a window position off the display is clamped back
onto it (a strip stays visible), so the window is also minimized; a minimized window
still renders and takes screenshots, and a tab opened in the background takes no focus.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import weakref
from collections.abc import Awaitable, Callable
from typing import Any, cast

from playwright.async_api import BrowserContext, Page
from playwright.async_api import Error as PlaywrightError

__all__ = ["OFFSCREEN_ARG", "hide_window", "open_background_page", "show_window"]

_log = logging.getLogger(__name__)

OFFSCREEN_ARG = "--window-position=-32000,-32000"
"""Where the fallback window opens: off the display (clamped onto it on macOS)."""

_SHOWN_AT = {"left": 80, "top": 80}
_ON_SCREEN_PX = 100
"""A window with less than this of itself right of / below the display origin is off-screen."""
_RESTORE_POLLS = 20
_RESTORE_POLL_S = 0.1
_TAB_POLLS = 100
_TAB_POLL_S = 0.05

_shown: weakref.WeakSet[BrowserContext] = weakref.WeakSet()
"""Browsers whose window a handoff brought on screen: never hidden again (another job's
new tab must not minimize the window the member is solving a check in)."""


async def _send(
    context: BrowserContext, page: Page, method: str, params: dict[str, Any]
) -> dict[str, Any]:
    """One CDP command on a session of ``page`` (detached again after)."""
    cdp = await context.new_cdp_session(page)
    send = cast(
        "Callable[[str, dict[str, Any]], Awaitable[dict[str, Any]]]",
        cdp.send,  # pyright: ignore[reportUnknownMemberType]
    )
    try:
        return await send(method, params)
    finally:
        await cdp.detach()


async def _window(context: BrowserContext, page: Page) -> tuple[int, dict[str, Any]]:
    found = await _send(context, page, "Browser.getWindowForTarget", {})
    return int(found["windowId"]), cast("dict[str, Any]", found["bounds"])


async def _set_bounds(
    context: BrowserContext, page: Page, window: int, bounds: dict[str, Any]
) -> None:
    await _send(context, page, "Browser.setWindowBounds", {"windowId": window, "bounds": bounds})


async def hide_window(context: BrowserContext, page: Page) -> None:
    """Move ``page``'s window off the display and minimize it, unless it is minimized
    already. A failure only logs: the window then stays where it is."""
    if context in _shown:
        return
    try:
        window, bounds = await _window(context, page)
        if bounds.get("windowState") == "minimized":
            return  # moving a minimized window can bring it back (and take focus)
        await _set_bounds(context, page, window, {"left": -32000, "top": -32000})
        await _set_bounds(context, page, window, {"windowState": "minimized"})
    except PlaywrightError as exc:
        _log.warning("could not move the browser window out of the way: %s", exc.message[:120])


async def _target_id(context: BrowserContext, page: Page) -> str:
    info = await _send(context, page, "Target.getTargetInfo", {})
    return str(info["targetInfo"]["targetId"])


async def open_background_page(context: BrowserContext) -> Page:
    """A new tab opened in the background (no focus taken), or an ordinary new tab when
    that is not possible. The tab is found by its target id, never taken for another
    job's tab or popup opening at the same time."""
    if context.pages:
        try:
            created = await _send(
                context,
                context.pages[0],
                "Target.createTarget",
                {"url": "about:blank", "background": True},
            )
            target = str(created["targetId"])
            checked: set[Page] = set()
            for _ in range(_TAB_POLLS):
                for page in [p for p in context.pages if p not in checked]:
                    checked.add(page)
                    with contextlib.suppress(PlaywrightError):  # a tab closing meanwhile
                        if await _target_id(context, page) == target:
                            return page
                await asyncio.sleep(_TAB_POLL_S)
            _log.warning("the background tab did not show up")
        except PlaywrightError as exc:
            _log.warning("could not open a background tab: %s", exc.message[:120])
    return await context.new_page()


async def show_window(context: BrowserContext, page: Page) -> bool:
    """Bring ``page``'s window on screen when it is minimized or off the display, so the
    member can act in it (a handoff), and show its tab. True when it was moved; a window
    already on screen is left alone. A failure only logs."""
    try:
        window, bounds = await _window(context, page)
        moved = bounds.get("windowState") == "minimized"
        if moved:
            await _set_bounds(context, page, window, {"windowState": "normal"})
            for _ in range(_RESTORE_POLLS):  # the state changes before the position may
                _, bounds = await _window(context, page)
                if bounds.get("windowState") == "normal":
                    break
                await asyncio.sleep(_RESTORE_POLL_S)
        if (
            bounds.get("left", 0) + bounds.get("width", 0) < _ON_SCREEN_PX
            or bounds.get("top", 0) + bounds.get("height", 0) < _ON_SCREEN_PX
        ):
            await _set_bounds(context, page, window, dict(_SHOWN_AT))
            moved = True
        if moved:
            _shown.add(context)
            await page.bring_to_front()
    except PlaywrightError as exc:
        _log.warning("could not bring the browser window on screen: %s", exc.message[:120])
        return False
    return moved
