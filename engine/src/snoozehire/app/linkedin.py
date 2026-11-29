"""LinkedIn page reads in the member's own browser, for discovery, the post collector and
the LinkedIn inbox (ADR-0005, S1, S3, S7, TM9).

:class:`BrowserPages` opens a tab in the member's browser runtime (their persistent
profile on a laptop, their worker's Chromium over CDP on the team server), navigates,
scrolls, reads the HTML and closes the tab. It never clicks, types or runs scripts.

Its own checks come before any navigation:

* the host must be one of the pinned LinkedIn hosts (S3);
* a real (non-loopback) host is only reachable while ``browser.live`` is on, so a
  development checkout or a test can never touch LinkedIn by accident (BUILD_BRIEF
  rule 2).

Budget charging, pacing and account-health checks stay with the callers
(:class:`~snoozehire.collector.linkedin.BudgetedLinkedIn` and the discovery LinkedIn
source), which charge the shared LinkedIn action budget before every read (S1).
"""

from __future__ import annotations

from collections.abc import Sequence

from playwright.async_api import Error as PlaywrightError

from snoozehire.browser.hosts import HostPin, host_of
from snoozehire.collector.linkedin import PageSnapshot
from snoozehire.contracts._base import MemberId
from snoozehire.discovery.fetch import FetchedPage, FetchError

from .sessions import BrowserSessionFactory

__all__ = ["BrowserPageFetcher", "BrowserPages", "linkedin_hosts"]

_SCROLL_PIXELS = 1400


def linkedin_hosts(base_url: str, extra: Sequence[str] = ()) -> tuple[str, ...]:
    """The hosts LinkedIn reads are pinned to: the base URL's host plus ``extra``."""
    hosts = [host_of(base_url), *(h.strip().lower() for h in extra)]
    return tuple(dict.fromkeys(h for h in hosts if h))


class BrowserPages:
    """A :class:`~snoozehire.collector.linkedin.PageSource` in one member's own browser."""

    def __init__(
        self, sessions: BrowserSessionFactory, member_id: MemberId, *, hosts: Sequence[str]
    ) -> None:
        self._sessions = sessions
        self._member = member_id
        self._hosts = frozenset(h.lower() for h in hosts)

    @property
    def member_id(self) -> MemberId:
        """The member whose browser this reads in."""
        return self._member

    def _pin(self) -> HostPin:
        return HostPin(self._hosts, live=self._sessions.browser_settings(self._member).live)

    def reachable(self, url: str) -> bool:
        """True when ``url`` is pinned and may be contacted (live switch, loopback)."""
        return self._pin().allows_url(url)

    async def fetch(self, url: str, *, scrolls: int = 0) -> PageSnapshot:
        """Open ``url`` in a new tab, scroll ``scrolls`` times, read it, close the tab.

        Raises :class:`~snoozehire.browser.hosts.DomainNotAllowed` (or
        ``LiveSitesDisabled``) before navigating to a host that is not allowed."""
        self._pin().check_navigation(url)
        settings = self._sessions.browser_settings(self._member)
        runtime = await self._sessions.runtime(self._member)
        page = await runtime.context.new_page()
        try:
            response = await page.goto(
                url, wait_until="domcontentloaded", timeout=settings.navigation_timeout_ms
            )
            for _ in range(max(0, scrolls)):
                await page.mouse.wheel(0, _SCROLL_PIXELS)
                await page.wait_for_timeout(settings.settle_timeout_ms)
            html = await page.content()
            final = page.url
        finally:
            await page.close()
        status = response.status if response is not None else 200
        return PageSnapshot(url=final, html=html, status=status)


class BrowserPageFetcher:
    """The discovery :class:`~snoozehire.discovery.fetch.PageFetcher` on :class:`BrowserPages`."""

    def __init__(self, pages: BrowserPages) -> None:
        self._pages = pages

    async def fetch(self, url: str) -> FetchedPage:
        """Load ``url``; a browser failure becomes :class:`FetchError`."""
        try:
            snapshot = await self._pages.fetch(url)
        except PlaywrightError as exc:
            raise FetchError(f"{type(exc).__name__}: {exc.message.splitlines()[0]}") from exc
        return FetchedPage(url=snapshot.url, status=snapshot.status, html=snapshot.html)
