"""BF1: check the posting is still open with one plain HTTP request, before the browser.

Per-ATS "closed" signs (Greenhouse, Lever, Ashby, Workday, Workable, LinkedIn, generic)
turn a 404/410 or a "no longer accepting applications" page into ``closed``; a 403/429
or a challenge page is ``blocked`` (BF5, never retried around); anything else is
``open``. No browser, no LLM, one GET.

Real portals are only contacted when the caller passes ``live=True`` (or its own HTTP
client); tests use ``httpx.MockTransport``.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from enum import StrEnum

import httpx

from snoozehire.contracts.jobs import PortalKind

from .hosts import host_of, is_loopback_host
from .walls import WallKind, detect_wall

__all__ = ["PostingCheck", "PostingStatus", "check_posting_open", "closed_signs_for"]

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
