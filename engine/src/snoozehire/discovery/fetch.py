"""Page fetchers for HTML sources (LinkedIn search, A1, A3).

A :class:`PageFetcher` returns one page's final URL, HTTP status and HTML. Sources never
open a browser themselves:

* :class:`HttpPageFetcher` (httpx) serves the local testbed and saved fixtures in tests.
* :class:`PlaywrightPageFetcher` drives the member's own signed-in browser page (the
  browser module attaches it over CDP). It is a **live-only** path: it only runs when a
  member enables a LinkedIn search, and its test is marked ``live``.

Every page load through a LinkedIn fetcher is charged to the shared LinkedIn budget by
the calling source before :meth:`PageFetcher.fetch` is called (S1).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Protocol, runtime_checkable

import httpx

if TYPE_CHECKING:  # pragma: no cover
    from playwright.async_api import Page

__all__ = ["FetchError", "FetchedPage", "HttpPageFetcher", "PageFetcher", "PlaywrightPageFetcher"]


class FetchError(Exception):
    """The page could not be loaded at all (network failure, timeout)."""


@dataclass(frozen=True, slots=True)
class FetchedPage:
    """One loaded page. ``html`` is untrusted (S3)."""

    url: str
    status: int
    html: str


@runtime_checkable
class PageFetcher(Protocol):
    """Loads one page and returns it."""

    async def fetch(self, url: str) -> FetchedPage:
        """Load ``url``; raise :class:`FetchError` when nothing could be loaded."""
        ...


class HttpPageFetcher:
    """Fetch pages with an :class:`httpx.AsyncClient` (testbed, fixtures)."""

    def __init__(self, client: httpx.AsyncClient) -> None:
        self._client = client

    async def fetch(self, url: str) -> FetchedPage:
        """GET ``url`` following redirects."""
        try:
            response = await self._client.get(url, follow_redirects=True)
        except httpx.HTTPError as exc:
            raise FetchError(f"{type(exc).__name__}: {exc}") from exc
        return FetchedPage(url=str(response.url), status=response.status_code, html=response.text)


class PlaywrightPageFetcher:  # pragma: no cover - live only, needs a signed-in browser
    """Load pages in the member's persistent, signed-in browser page (live only).

    Waits for the DOM, scrolls a few times so lazy-loaded results and descriptions
    render (A3), then returns the page HTML. Normal pacing between page loads is the
    caller's job; nothing here tries to hide automation (requirements §5.3).
    """

    def __init__(self, page: Page, *, settle_ms: int = 1500, scrolls: int = 3) -> None:
        self._page = page
        self._settle_ms = settle_ms
        self._scrolls = scrolls

    async def fetch(self, url: str) -> FetchedPage:
        """Navigate, let lazy content load, and return the page."""
        try:
            response = await self._page.goto(url, wait_until="domcontentloaded")
            for _ in range(self._scrolls):
                await self._page.mouse.wheel(0, 2000)
                await self._page.wait_for_timeout(self._settle_ms)
            html = await self._page.content()
        except Exception as exc:  # playwright raises its own error types
            raise FetchError(f"{type(exc).__name__}: {exc}") from exc
        status = response.status if response is not None else 0
        return FetchedPage(url=self._page.url, status=status, html=html)
