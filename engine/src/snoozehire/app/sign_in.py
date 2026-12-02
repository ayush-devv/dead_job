"""The laptop's sign-in window: a site's sign-in page in the member's own SnoozeHire
browser profile (TM4, ADR-0005).

The member signs in themself, two-factor check included; SnoozeHire never sees the
password and only reuses the session the profile keeps. The window is the engine's
persistent Chromium profile (not the member's everyday browser), opened headed with no
gate: it is the member browsing, not the engine acting. Closing the window (or 30
minutes passing) closes the browser, which writes the session to disk.

Only one window per member at a time: Chromium allows one process per profile, so an
apply run that holds the profile makes the launch fail with a readable message.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Mapping
from types import MappingProxyType

from playwright.async_api import BrowserContext
from playwright.async_api import Error as PlaywrightError

from snoozehire.browser.runtime import BrowserRuntime
from snoozehire.browser.settings import BrowserMode
from snoozehire.contracts._base import MemberId

from .engine import Engine

__all__ = ["SIGN_IN_URLS", "LocalSignInLauncher"]

_log = logging.getLogger(__name__)

SIGN_IN_URLS: Mapping[str, str] = MappingProxyType(
    {
        "linkedin": "https://www.linkedin.com/login",
        "naukri": "https://www.naukri.com/nlogin/login",
    }
)
"""Where each site's sign-in starts."""

_WINDOW_SIZE = "--window-size=1280,900"
"""Room for LinkedIn's sign-in check with its buttons; the member can resize it."""
_MAX_OPEN_SECONDS = 30 * 60
_POLL_SECONDS = 1.0


class LocalSignInLauncher:
    """Opens a headed window of the member's SnoozeHire profile at a sign-in page."""

    def __init__(
        self,
        engine: Engine,
        *,
        urls: Mapping[str, str] = SIGN_IN_URLS,
        headless: bool = False,
        max_open_seconds: float = _MAX_OPEN_SECONDS,
    ) -> None:
        """``headless`` and ``urls`` exist for tests; a member always gets a window."""
        self._engine = engine
        self._urls = urls
        self._headless = headless
        self._max_open = max_open_seconds
        self._open: dict[MemberId, asyncio.Task[None]] = {}

    def is_open(self, member_id: MemberId) -> bool:
        """True while the member's sign-in window is open."""
        task = self._open.get(member_id)
        return task is not None and not task.done()

    async def open_sign_in(self, member_id: MemberId, site: str) -> str:
        """Open the window and return what the member should do next."""
        url = self._urls.get(site)
        if url is None:
            return f"Signing in to {site} from here is not supported."
        if self.is_open(member_id):
            return "The SnoozeHire browser is already open: sign in there, then close it."
        settings = self._engine.sessions.browser_settings(member_id)
        if settings.mode is not BrowserMode.PERSISTENT:
            return "This browser keeps no sign-ins, so there is nothing to sign in to here."
        if not await self._engine.sessions.release_idle(member_id):
            # The engine's own browser holds the profile for a run (one browser per
            # profile); an idle one was just stopped and starts again on next use.
            return "The SnoozeHire browser is busy with a run right now: try again when it ends."
        runtime = BrowserRuntime(
            settings.model_copy(
                update={
                    "headless": self._headless,
                    "chromium_args": [*settings.chromium_args, _WINDOW_SIZE],
                }
            ),
            member_id=member_id,
            data_dir=self._engine.settings.data_dir,
            window_sized=True,  # an ordinary window: pages fill it and follow resizing
        )
        try:
            context = await runtime.start()
        except PlaywrightError as exc:
            await runtime.stop()
            _log.warning("sign-in browser for %s did not start: %s", member_id, exc.message)
            return (
                "The SnoozeHire browser could not start. If a run is using it right now, "
                "try again when the run ends; otherwise run 'snoozehire doctor'."
            )
        page = context.pages[0] if context.pages else await context.new_page()
        try:
            await page.goto(url, wait_until="domcontentloaded", timeout=30_000)
        except PlaywrightError as exc:  # slow or offline: the window is still usable
            _log.info("sign-in page for %s did not load yet: %s", member_id, exc.message)
        self._open[member_id] = asyncio.create_task(self._close_when_done(runtime, context))
        return (
            f"A SnoozeHire browser window opened at the {site.capitalize()} sign-in page. "
            "Sign in there (including any code), close the window, then continue here."
        )

    async def _close_when_done(self, runtime: BrowserRuntime, context: BrowserContext) -> None:
        """Wait until the member closes the window (or the time limit), then close the
        browser so the session is written to the profile."""
        waited = 0.0
        try:
            while context.pages and waited < self._max_open:
                await asyncio.sleep(_POLL_SECONDS)
                waited += _POLL_SECONDS
        except PlaywrightError:
            pass  # the browser went away on its own
        finally:
            await runtime.stop()

    async def close_all(self) -> None:
        """Close every open sign-in window (console shutdown)."""
        tasks = [t for t in self._open.values() if not t.done()]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self._open.clear()
