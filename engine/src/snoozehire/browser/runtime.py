"""Browser runtime: CDP attach to the member's worker Chromium, or a local persistent
profile on a laptop (ADR-0005 decision 1, ADR-0011, TM4, TM9).

* **Server mode** (``BrowserMode.CDP``): the worker container runs a headed Chromium in
  Xvfb with the member's persistent profile; the engine attaches with
  ``connect_over_cdp`` on the internal network only. The member signs in through noVNC;
  sessions survive between runs because the profile lives in the worker.
* **Laptop mode** (``BrowserMode.PERSISTENT``): a local headed Chromium with a
  persistent profile under the member's data directory.
* **Ephemeral** (tests, dry runs): a throw-away Chromium.

Model runs never get a browser of their own: everything goes through
:class:`~snoozehire.browser.session.GatedSession`.
"""

from __future__ import annotations

import ipaddress
from pathlib import Path
from types import TracebackType
from typing import Self
from urllib.parse import urlsplit

from playwright.async_api import Browser, BrowserContext, Playwright, async_playwright

from snoozehire.contracts.adapters import ApplyJob

from .evidence import safe_segment
from .session import GatedSession, SessionDeps
from .settings import BrowserMode, BrowserSettings
from .window import OFFSCREEN_ARG, hide_window, open_background_page

__all__ = ["BrowserRuntime", "default_profile_dir", "validate_cdp_url"]

_DEFAULT_ARGS: tuple[str, ...] = ()
"""No extra flags: no fingerprint spoofing, stealth flags or user-agent overrides (§5.3).

Contexts the runtime creates block service workers: a worker's requests have no frame,
so the gate could not tell whose they are (S3, H4)."""


def default_profile_dir(data_dir: Path, member_id: str) -> Path:
    """The persistent profile directory of one member (TM9: never shared)."""
    return data_dir / "browser" / safe_segment(member_id) / "profile"


def validate_cdp_url(url: str) -> str:
    """Accept only CDP endpoints on loopback, private or single-label internal hosts.

    The CDP port must never be reachable from the internet (ADR-0007 control 5).
    """
    parts = urlsplit(url)
    if parts.scheme not in {"http", "https", "ws", "wss"}:
        msg = f"CDP URL must be http(s) or ws(s), got {parts.scheme!r}"
        raise ValueError(msg)
    host = (parts.hostname or "").lower()
    if not host:
        msg = "CDP URL has no host"
        raise ValueError(msg)
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        internal = "." not in host or host.endswith((".internal", ".local", ".lan", ".localhost"))
        if host == "localhost" or internal:
            return url
        msg = f"CDP host {host!r} is not on an internal network"
        raise ValueError(msg) from None
    if ip.is_loopback or ip.is_private or ip.is_link_local:
        return url
    msg = f"CDP host {host!r} is a public address"
    raise ValueError(msg)


class BrowserRuntime:
    """Owns Playwright and the member's browser context; opens gated sessions.

    Use as an async context manager::

        async with BrowserRuntime(settings, member_id="asha", data_dir=path) as runtime:
            session = await runtime.open_session(job, deps)
    """

    def __init__(
        self,
        settings: BrowserSettings,
        *,
        member_id: str,
        data_dir: Path,
        window_sized: bool = False,
        offscreen: bool = False,
    ) -> None:
        """``window_sized``: pages take the real window's size and follow it when the
        member resizes (Playwright's default is a fixed 1280x720 page, which cut off
        parts of LinkedIn's sign-in check). For windows a person uses.

        ``offscreen``: a visible persistent-profile window that stays out of the way
        (minimized, off the display, tabs opened in the background) until a handoff
        brings it on screen (:mod:`.window`): a headless member's visible fallback."""
        self._settings = settings
        self._member_id = member_id
        self._data_dir = data_dir
        self._window_sized = window_sized
        self._offscreen = (
            offscreen and settings.mode is BrowserMode.PERSISTENT and not settings.headless
        )
        self._playwright: Playwright | None = None
        self._browser: Browser | None = None
        self._context: BrowserContext | None = None
        self._owns_context = True
        self._closed = False

    def closed(self) -> bool:
        """True when the browser went away under this runtime (the member closed the
        window, or it crashed): every new tab would fail, so start a new runtime."""
        return self._closed

    def mark_closed(self) -> None:
        """Record that the browser is gone though its ``close`` event never came (seen
        live: Chrome quit and every later tab failed with "Target page, context or
        browser has been closed"), so the next caller starts a new runtime."""
        self._closed = True

    @property
    def headless(self) -> bool:
        """True when this runtime's browser runs with no window."""
        return self._settings.headless

    def idle(self) -> bool:
        """True when no tab shows a page (a stop now interrupts nobody's work). A second
        tab counts as in use even while blank: it was just opened and is about to load."""
        if self._context is None:
            return True
        pages = self._context.pages
        return len(pages) <= 1 and all(page.url in {"", "about:blank"} for page in pages)

    @property
    def profile_dir(self) -> Path:
        """Where the persistent profile lives (laptop mode)."""
        return self._settings.profile_dir or default_profile_dir(self._data_dir, self._member_id)

    @property
    def context(self) -> BrowserContext:
        """The running browser context."""
        if self._context is None:
            msg = "browser runtime is not started"
            raise RuntimeError(msg)
        return self._context

    async def __aenter__(self) -> Self:
        await self.start()
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        await self.stop()

    async def start(self) -> BrowserContext:
        """Start Playwright and attach to or launch Chromium per ``settings.mode``."""
        if self._context is not None:
            return self._context
        self._playwright = await async_playwright().start()
        chromium = self._playwright.chromium
        args = [*_DEFAULT_ARGS, *self._settings.chromium_args]
        if self._offscreen:
            args.append(OFFSCREEN_ARG)
        mode = self._settings.mode
        if mode is BrowserMode.CDP:
            if not self._settings.cdp_url:
                msg = "browser.cdp_url is required in cdp mode"
                raise ValueError(msg)
            self._browser = await chromium.connect_over_cdp(
                validate_cdp_url(self._settings.cdp_url)
            )
            contexts = self._browser.contexts
            # The worker's own context keeps its service workers (no option for an
            # existing context): each gated page bypasses them instead (S3).
            self._context = (
                contexts[0]
                if contexts
                else await self._browser.new_context(service_workers="block")
            )
            self._owns_context = not contexts
        elif mode is BrowserMode.PERSISTENT:
            profile = self.profile_dir
            profile.mkdir(parents=True, exist_ok=True)
            headless = self._settings.headless
            self._context = await chromium.launch_persistent_context(
                str(profile),
                headless=headless,
                # Headless with the member's profile: the full Chromium in its new headless
                # mode, which behaves like the visible browser (the default headless shell
                # is a reduced build).
                channel="chromium" if headless else None,
                args=args,
                accept_downloads=False,
                service_workers="block",
                no_viewport=self._window_sized,
            )
            if self._offscreen and self._context.pages:
                await hide_window(self._context, self._context.pages[0])
        else:
            self._browser = await chromium.launch(headless=self._settings.headless, args=args)
            self._context = await self._browser.new_context(
                accept_downloads=False, service_workers="block"
            )
        self._closed = False
        self._context.on("close", lambda _ctx: setattr(self, "_closed", True))
        return self._context

    async def stop(self) -> None:
        """Close what this runtime opened; an attached worker browser keeps running."""
        try:
            if self._context is not None and self._owns_context:
                await self._context.close()
            if self._browser is not None and self._settings.mode is not BrowserMode.CDP:
                await self._browser.close()
        finally:
            self._context = None
            self._browser = None
            if self._playwright is not None:
                await self._playwright.stop()
                self._playwright = None

    async def open_session(self, job: ApplyJob, deps: SessionDeps) -> GatedSession:
        """Open a gated session for ``job`` (one member, one opportunity, TM9)."""
        if job.member_id != self._member_id:
            msg = "job belongs to another member (TM9)"
            raise PermissionError(msg)
        if not self._offscreen:
            return await GatedSession.open(self.context, job, deps)
        page = await open_background_page(self.context)
        await hide_window(self.context, page)  # a new tab can bring the window back
        return await GatedSession.open(self.context, job, deps, page=page)
