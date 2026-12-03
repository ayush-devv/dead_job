"""Naukri job search in the member's own signed-in browser (A1, S1, S3).

Naukri's ordinary result pages (``naukri.com/<keywords>-jobs-in-<city>``) are read in
the member's browser like LinkedIn's, never through Naukri's internal search API (that
needs a signed header made to look like the site's own app). Every page is charged to
the member's daily ``naukri_actions_per_day`` before it is opened and paced with a
fixed interval; a CAPTCHA, block or warning stops the search (BF16: never confused with
zero results) and is never worked around.

Each result card gives the title, company, location and the job's page; the apply step
finds out on that page whether the job applies inside Naukri or on the company's site.
Card markup is read from the DOM facts open-source Naukri tools document (both the
current ``srp-jobtuple-wrapper`` and the older ``article.jobTuple`` layouts).
"""

from __future__ import annotations

import asyncio
import re
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from datetime import datetime
from urllib.parse import urlencode, urljoin

from bs4 import BeautifulSoup, Tag

from snoozehire.browser.walls import WallKind, detect_wall
from snoozehire.contracts.adapters import (
    CONTRACT_VERSION,
    DiscoveryResult,
    DiscoveryStatus,
    SearchQuery,
    SourceContext,
)
from snoozehire.contracts.errors import DomainNotAllowed, KillSwitchEngaged, ModulePaused
from snoozehire.contracts.jobs import (
    ApplyRoute,
    ApplyRouteKind,
    JobPosting,
    PortalKind,
    SourceKind,
    SourceRef,
)
from snoozehire.contracts.policy import BudgetCharge, BudgetKind, ModuleName, PolicyRefusal
from snoozehire.screening.locations import LocationResolver

from ..fetch import FetchedPage, FetchError, PageFetcher
from ..guard import ensure_running
from ..normalize import host_matches, host_of, parse_relative_age

__all__ = [
    "NAUKRI_JOB_ID",
    "SEARCH_READY_SELECTOR",
    "NaukriCard",
    "NaukriSearchSource",
    "parse_search_page",
]

NAUKRI_JOB_ID = "naukri_job_id"
"""``JobPosting.extras`` key of the Naukri job id."""

SEARCH_READY_SELECTOR = ".srp-jobtuple-wrapper, article.jobTuple"
"""Result cards, rendered by script after the page loads."""

_CARDS = ".srp-jobtuple-wrapper, article.jobTuple"
_TITLE = "a.title"
_COMPANY = "a.comp-name, .comp-name, a.subTitle, .subTitle"
_LOCATION = ".locWdth, .loc-wrap, li.location span, .location"
_EXPERIENCE = ".expwdth, .exp-wrap, li.experience span, .experience"
_POSTED = ".job-post-day, .type .fleft, .jobTupleFooter .fleft"
_JOB_ID = re.compile(r"-(\d{9,})(?:[/?#]|$)")
_SLUG = re.compile(r"[^a-z0-9]+")
RESULTS_PER_PAGE = 20


@dataclass(frozen=True, slots=True)
class NaukriCard:
    """One search result."""

    job_id: str
    title: str
    company: str
    location: str
    experience: str
    url: str
    posted: str


def _text(root: Tag, selector: str) -> str:
    found = root.select_one(selector)
    return " ".join(found.get_text(" ").split()) if found is not None else ""


def _attr(tag: Tag, name: str) -> str:
    value = tag.get(name)
    if value is None:
        return ""
    return value if isinstance(value, str) else " ".join(value)


def parse_search_page(html: str, *, base_url: str) -> list[NaukriCard]:
    """The result cards of one Naukri search page (untrusted HTML), in page order."""
    soup = BeautifulSoup(html, "html.parser")
    cards: list[NaukriCard] = []
    seen: set[str] = set()
    for card in soup.select(_CARDS):
        link = card.select_one(_TITLE)
        if link is None:
            continue
        url = urljoin(base_url + "/", _attr(link, "href").strip())
        match = _JOB_ID.search(url)
        job_id = _attr(card, "data-job-id").strip() or (match.group(1) if match else "")
        title = " ".join(link.get_text(" ").split()) or _attr(link, "title")
        if not job_id or not title or job_id in seen or "/job-listings-" not in url:
            continue
        seen.add(job_id)
        cards.append(
            NaukriCard(
                job_id=job_id,
                title=title,
                company=_text(card, _COMPANY),
                location=_text(card, _LOCATION),
                experience=_text(card, _EXPERIENCE),
                url=url.split("?", 1)[0],
                posted=_text(card, _POSTED),
            )
        )
    return cards


def _slug(text: str) -> str:
    return _SLUG.sub("-", text.casefold()).strip("-")


class NaukriBudgetRefused(Exception):
    """The daily Naukri action budget is spent; nothing was opened (S1)."""


class NaukriSearchSource:
    """Naukri search pages in the member's browser, within the daily Naukri budget (S1).
    Implements ``SourceAdapter``."""

    name = "naukri_search"
    kind = SourceKind.NAUKRI_SEARCH
    contract_version = CONTRACT_VERSION

    def __init__(
        self,
        fetcher: PageFetcher,
        *,
        base_url: str = "https://www.naukri.com",
        allowed_hosts: Sequence[str] = ("naukri.com",),
        resolver: LocationResolver | None = None,
        pacing_seconds: float = 6.0,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self._fetcher = fetcher
        self._base = base_url.rstrip("/")
        self._allowed = tuple(allowed_hosts)
        self._resolver = resolver or LocationResolver()
        self._pacing = pacing_seconds
        self._sleep = sleep
        self._loads = 0

    def search_url(self, query: SearchQuery, location: str, page: int) -> str:
        """The results URL of one page: Naukri's own path and its ``k``/``l`` filters."""
        words = ", ".join(query.keywords)
        path = f"{_slug(' '.join(query.keywords))}-jobs"
        if location:
            path += f"-in-{_slug(location)}"
        if page:
            path += f"-{page + 1}"
        params: dict[str, str] = {"k": words}
        if location:
            params["l"] = location
        if query.recency_hours:
            params["jobAge"] = "1"  # Naukri filters by whole days only
        elif query.recency_days:
            params["jobAge"] = str(query.recency_days)
        return f"{self._base}/{path}?{urlencode(params)}"

    async def _charge(self, ctx: SourceContext) -> None:
        decision = await ctx.policy.charge(
            ctx.member_id,
            ModuleName.DISCOVERY,
            [BudgetCharge(kind=BudgetKind.NAUKRI_ACTIONS_PER_DAY)],
        )
        if decision.allowed:
            return
        if decision.refusal is PolicyRefusal.KILL_SWITCH:
            raise KillSwitchEngaged(decision.detail)
        if decision.refusal is PolicyRefusal.PAUSED:
            raise ModulePaused(ModuleName.DISCOVERY.value, decision.detail)
        raise NaukriBudgetRefused(decision.detail)

    async def _load(self, url: str, ctx: SourceContext) -> FetchedPage:
        """Guard, charge, pace, then fetch (S1, H7). A page that redirected off the
        pinned hosts is discarded unread (S3)."""
        if not any(host_matches(host_of(url), allowed) for allowed in self._allowed):
            raise DomainNotAllowed(host_of(url))
        await ensure_running(ctx.policy, ctx.member_id)
        await self._charge(ctx)
        if self._loads:
            await self._sleep(self._pacing)  # a fixed interval, never random
        self._loads += 1
        page = await self._fetcher.fetch(url)
        landed = host_of(page.url)
        if not any(host_matches(landed, allowed) for allowed in self._allowed):
            msg = f"redirected off the pinned hosts to {landed!r}; page not read"
            raise FetchError(msg)
        return page

    async def discover(self, query: SearchQuery, ctx: SourceContext) -> DiscoveryResult:
        """Read result pages within the budget; never raises for blocks (BF16, S1)."""
        if not query.keywords:
            return DiscoveryResult(
                source=self.name, status=DiscoveryStatus.ZERO_RESULTS, detail="no keywords"
            )
        found: dict[str, JobPosting] = {}
        pages = 0
        status: DiscoveryStatus | None = None
        detail = ""
        locations = query.locations or [""]
        plan = [(loc, page) for page in range(query.pages) for loc in locations][: query.pages]
        done: set[str] = set()
        for location, page in plan:
            if location in done:
                continue
            url = self.search_url(query, location, page)
            try:
                fetched = await self._load(url, ctx)
            except NaukriBudgetRefused as exc:
                status, detail = DiscoveryStatus.BUDGET_EXHAUSTED, str(exc)
                break
            except FetchError as exc:
                status, detail = DiscoveryStatus.ERROR, str(exc)
                break
            cards = parse_search_page(fetched.html, base_url=self._base)
            wall = detect_wall(
                fetched.url,
                BeautifulSoup(fetched.html, "html.parser").get_text(" "),
                status=fetched.status,
                naukri=True,
            )
            if wall is not None and wall.kind is not WallKind.DAILY_LIMIT and not cards:
                status, detail = DiscoveryStatus.BLOCKED, f"{wall.kind.value}: {wall.detail}"
                break
            if fetched.status >= 500:
                status, detail = DiscoveryStatus.ERROR, f"HTTP {fetched.status}"
                break
            pages += 1
            if len(cards) < RESULTS_PER_PAGE:
                done.add(location)
            for card in cards:
                found.setdefault(card.job_id, self._posting(card, ctx.now))
        postings = list(found.values())
        if status is None:
            status = DiscoveryStatus.OK if postings else DiscoveryStatus.ZERO_RESULTS
        return DiscoveryResult(
            source=self.name,
            status=status,
            postings=postings if status is not DiscoveryStatus.ZERO_RESULTS else [],
            pages_fetched=pages,
            actions_used=self._loads,
            detail=detail,
        )

    def _posting(self, card: NaukriCard, now: datetime) -> JobPosting:
        return JobPosting.model_validate(
            {
                "title": card.title[:512],
                "company": (card.company or "Unknown company")[:512],
                "locations": self._resolver.parse(card.location) if card.location else [],
                "apply_route": ApplyRoute(
                    kind=ApplyRouteKind.EXTERNAL_PORTAL, url=card.url, portal=PortalKind.NAUKRI
                ),
                "source_refs": [
                    SourceRef(
                        source=SourceKind.NAUKRI_SEARCH,
                        source_job_id=card.job_id,
                        url=card.url,
                        seen_at=now,
                    )
                ],
                "posted_at": parse_relative_age(card.posted, now) if card.posted else None,
                "extras": {NAUKRI_JOB_ID: card.job_id},
            }
        )
