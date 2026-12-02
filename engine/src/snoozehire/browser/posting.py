"""BF1: check the posting is still open with one plain HTTP request, before the browser.

Per-ATS "closed" signs (Greenhouse, Lever, Ashby, Workday, Workable, LinkedIn, generic)
turn a 404/410 or a "no longer accepting applications" page into ``closed``; a 403/429
or a challenge page is ``blocked`` (BF5, never retried around); anything else is
``open``. No browser, no LLM, one GET.

Real portals are only contacted when the caller passes ``live=True`` (or its own HTTP
client); tests use ``httpx.MockTransport``.

:class:`HttpPostingChecker` is the job workflow's BF1 step: before any tailoring and
before the browser, one GET of the posting page (the job's own page on the apply host,
else the apply URL). LinkedIn pages are never fetched this way (S1: only the member's
browser session reads LinkedIn); every hop of a redirect obeys ``browser.live``, and
``*.localhost`` names always mean loopback (RFC 6761), as in the testbed.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass
from enum import StrEnum

import httpx

from snoozehire.contracts.jobs import ApplyRouteKind, JobPosting, PortalKind

from .hosts import host_matches, host_of, is_loopback_host
from .walls import WallKind, detect_wall

__all__ = [
    "HttpPostingChecker",
    "PostingCheck",
    "PostingStatus",
    "check_posting_open",
    "closed_notice",
    "closed_signs_for",
]

_USER_AGENT = "SnoozeHire/0.1 (+posting check; one request)"
_MAX_BODY = 500_000


class PostingStatus(StrEnum):
    """Result of the BF1 check."""

    OPEN = "open"
    CLOSED = "closed"
    BLOCKED = "blocked"
    UNKNOWN = "unknown"


@dataclass(frozen=True, slots=True)
class PostingCheck:
    """The BF1 verdict with its reason (PR-6)."""

    status: PostingStatus
    reason: str
    http_status: int | None = None
    final_url: str | None = None


_GENERIC_CLOSED = (
    r"no longer (?:accepting applications|available|open|active|exists)",
    r"(?:this|the) (?:job|position|posting|role|requisition) (?:has been |is )?"
    r"(?:closed|filled|expired|removed)",
    r"(?:job|position|posting) (?:is )?(?:closed|expired|not found)",
    r"applications? (?:are |is )?(?:now )?closed",
    r"we(?:'re| are) no longer (?:hiring|accepting)",
)
_PORTAL_CLOSED: dict[PortalKind, tuple[str, ...]] = {
    PortalKind.GREENHOUSE: (
        r"the job you are looking for is no longer open",
        r"sorry, but we can'?t find that page",
    ),
    PortalKind.LEVER: (r"sorry, (?:we couldn'?t find|this job)", r"this posting (?:is )?closed"),
    PortalKind.ASHBY: (r"job not found", r"this job (?:is )?no longer (?:available|accepting)"),
    PortalKind.WORKDAY: (
        r"the page you are looking for doesn'?t exist",
        r"this job posting is no longer available",
    ),
    PortalKind.WORKABLE: (r"this job is no longer available",),
    PortalKind.LINKEDIN: (r"no longer accepting applications",),
}
_CLOSED_URL = re.compile(
    r"[?&](?:error=true|closed=1)|/(?:404|not-?found|job-closed)(?:[/?#]|$)", re.I
)


def closed_signs_for(portal: PortalKind) -> tuple[re.Pattern[str], ...]:
    """The compiled "closed" phrases for ``portal`` plus the generic ones."""
    phrases = (*_PORTAL_CLOSED.get(portal, ()), *_GENERIC_CLOSED)
    return tuple(re.compile(p, re.IGNORECASE) for p in phrases)


def _text_of(html: str) -> str:
    text = re.sub(r"(?is)<(script|style)\b.*?</\1>", " ", html)
    text = re.sub(r"(?s)<[^>]+>", " ", text)
    return " ".join(text.split())


_RENDERED_CLOSED = tuple(
    re.compile(p, re.IGNORECASE)
    for p in (
        r"no longer accepting applications",
        r"(?:this|the) (?:job|position|posting|role|requisition|vacancy|opening) "
        r"(?:has been |is )?(?:closed|filled|expired|removed|no longer (?:available|open))",
        r"applications? (?:for this (?:job|position|role) )?(?:are |is )?(?:now )?closed",
        r"we(?:'re| are) no longer accepting applications",
    )
)
"""Closed-job phrases for a rendered page: job-specific only. The generic ones the
posting check uses ("no longer active") also match an expired link or a similar-jobs
widget on a live posting's page."""


def closed_notice(html: str, portal: PortalKind) -> str | None:
    """The "no longer accepting applications" phrase a rendered page shows (BF1), or
    None. For a page the browser rendered: some careers sites draw the notice with
    JavaScript, so a plain fetch of the page never sees it. Only job-specific phrases
    count (:data:`_RENDERED_CLOSED`, plus the portal's own)."""
    text = _text_of(html)[:50_000]
    portal_signs = tuple(re.compile(p, re.IGNORECASE) for p in _PORTAL_CLOSED.get(portal, ()))
    for sign in (*portal_signs, *_RENDERED_CLOSED):
        match = sign.search(text)
        if match is not None:
            return match.group(0)
    return None


async def check_posting_open(
    url: str,
    *,
    portal: PortalKind = PortalKind.UNKNOWN,
    client: httpx.AsyncClient | None = None,
    live: bool = False,
    request_timeout_s: float = 15.0,
) -> PostingCheck:
    """Run the BF1 check for ``url`` with exactly one GET (redirects followed)."""
    host = host_of(url)
    if client is None and not live and not is_loopback_host(host):
        return PostingCheck(PostingStatus.UNKNOWN, "live checks are disabled (browser.live)")
    owned = client is None
    http = client or httpx.AsyncClient(
        timeout=request_timeout_s, follow_redirects=True, headers={"User-Agent": _USER_AGENT}
    )
    try:
        response = await http.get(url)
    except httpx.HTTPError as exc:
        return PostingCheck(PostingStatus.UNKNOWN, f"request failed: {type(exc).__name__}")
    finally:
        if owned:
            await http.aclose()
    final_url = str(response.url)
    code = response.status_code
    if code in {404, 410}:
        return PostingCheck(PostingStatus.CLOSED, f"HTTP {code}", code, final_url)
    body = response.text[:_MAX_BODY]
    text = _text_of(body)
    wall = detect_wall(final_url, text, status=code)
    if wall is not None and wall.kind in {WallKind.CAPTCHA, WallKind.BOT_WALL}:
        return PostingCheck(PostingStatus.BLOCKED, wall.detail, code, final_url)
    if code >= 500:
        return PostingCheck(PostingStatus.UNKNOWN, f"HTTP {code}", code, final_url)
    if _CLOSED_URL.search(final_url):
        return PostingCheck(
            PostingStatus.CLOSED, "redirected to a closed-posting URL", code, final_url
        )
    for pattern in closed_signs_for(portal):
        match = pattern.search(text)
        if match:
            return PostingCheck(PostingStatus.CLOSED, match.group(0)[:120], code, final_url)
    if code >= 400:
        return PostingCheck(PostingStatus.UNKNOWN, f"HTTP {code}", code, final_url)
    return PostingCheck(PostingStatus.OPEN, "no closed signs", code, final_url)


class _GatedTransport(httpx.AsyncBaseTransport):
    """Connects ``*.localhost`` names to 127.0.0.1 (RFC 6761) and refuses every
    non-loopback host unless ``live`` is on, on every hop of a redirect."""

    def __init__(self, *, live: bool) -> None:
        self._live = live
        self._inner = httpx.AsyncHTTPTransport()

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        host = request.url.host
        if not self._live and not is_loopback_host(host):
            msg = f"live checks are disabled (browser.live): {host}"
            raise httpx.ConnectError(msg, request=request)
        if host.endswith(".localhost"):
            request.url = request.url.copy_with(host="127.0.0.1")  # the Host header stays
        return await self._inner.handle_async_request(request)

    async def aclose(self) -> None:
        await self._inner.aclose()


class HttpPostingChecker:
    """BF1 for the job workflow: is the posting still open, before tailoring and before
    the browser? One plain GET; ``UNKNOWN`` (go on) when there is nothing safe to fetch."""

    def __init__(
        self,
        *,
        live: bool,
        linkedin_hosts: Sequence[str] = ("linkedin.com",),
        browser_only_hosts: Sequence[str] = ("naukri.com",),
        timeout_s: float = 15.0,
    ) -> None:
        self._live = live
        self._linkedin = (*linkedin_hosts, *browser_only_hosts)
        self._timeout = timeout_s

    def url_for(self, posting: JobPosting) -> str | None:
        """The page to check: the job's own page on the apply host (a source URL), else
        the apply URL; None for routes without a portal page, on LinkedIn (S1), or on a
        site only the member's own browser reads (Naukri: a plain fetch meets its bot
        defences, and its pages are paced and counted in the browser)."""
        route = posting.apply_route
        if route.kind is not ApplyRouteKind.EXTERNAL_PORTAL or not route.url:
            return None
        apply_host = host_of(route.url)
        if not apply_host or self._is_linkedin(apply_host):
            return None
        for ref in posting.source_refs:
            if ref.url and host_of(ref.url) == apply_host:
                return ref.url
        return route.url

    def _is_linkedin(self, host: str) -> bool:
        return any(host_matches(host, h) for h in self._linkedin)

    async def check(self, posting: JobPosting) -> PostingCheck:
        """Run the BF1 check for ``posting`` (never raises for network trouble)."""
        url = self.url_for(posting)
        if url is None:
            return PostingCheck(PostingStatus.UNKNOWN, "no portal page to check")
        if not self._live and not is_loopback_host(host_of(url)):
            return PostingCheck(PostingStatus.UNKNOWN, "live checks are disabled (browser.live)")
        async with httpx.AsyncClient(
            transport=_GatedTransport(live=self._live),
            timeout=self._timeout,
            follow_redirects=True,
            headers={"User-Agent": _USER_AGENT},
        ) as client:
            return await check_posting_open(url, portal=posting.apply_route.portal, client=client)
