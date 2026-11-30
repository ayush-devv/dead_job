"""LinkedIn job search (A1, A2, A3, S1, S7, LOC6).

:meth:`LinkedInSearchSource.discover` reads result pages and returns one card-level
posting per job (title, company, location, Easy Apply flag, LinkedIn job ID) without
opening each job: the runner pre-screens cards first and only opens promising ones with
:meth:`LinkedInSearchSource.enrich` (sizing §1: pre-screening drops about half).

Account safety (S1, S7):

* every page load is charged to the member's shared LinkedIn action budget **before**
  it is fetched; a refused charge means no fetch and a ``budget_exhausted`` result;
* page loads are paced (a fixed, normal delay; no randomised "humane" waits);
* the kill switch or a pause stops it between pages (H7);
* a warning, restriction or security-check page pauses every LinkedIn module, notifies
  the member through the policy layer and stops; a sign-in wall or rate limit returns
  ``blocked``. Nothing retries around either.
* only LinkedIn hosts are fetched (domain pinning, S3).

HTML structure follows LinkedIn's public job pages as saved in the fixtures; selectors
live in one place so a layout change is a one-file fix (X4, R4).
"""

from __future__ import annotations

import asyncio
import re
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import Any
from urllib.parse import urlencode

from bs4 import BeautifulSoup, Tag

from snoozehire.contracts.adapters import (
    CONTRACT_VERSION,
    DiscoveryResult,
    DiscoveryStatus,
    SearchQuery,
    SourceContext,
)
from snoozehire.contracts.errors import (
    AccountHealthWarning,
    AdapterError,
    Blocked,
    DomainNotAllowed,
    FailureKind,
)
from snoozehire.contracts.jobs import (
    ApplyRoute,
    ApplyRouteKind,
    JobPosting,
    ParkReason,
    PortalKind,
    SalarySource,
    SourceKind,
    SourceRef,
)
from snoozehire.contracts.resume import Level
from snoozehire.screening.locations import LocationResolver
from snoozehire.screening.salary import parse_salary
from snoozehire.screening.screener import CLOSED_EXTRA

from ..fetch import FetchedPage, FetchError, PageFetcher
from ..guard import LinkedInBudgetRefused, charge_linkedin, ensure_running, pause_linkedin
from ..normalize import (
    LINKEDIN_JOB_ID,
    detect_portal,
    host_matches,
    host_of,
    html_to_text,
    parse_relative_age,
    platform_keys,
    to_aware_datetime,
    unwrap_redirect,
)
from ..observations import REPOSTED_EXTRA

__all__ = [
    "EASY_APPLY_EXTRA",
    "JD_FETCHED_EXTRA",
    "LinkedInCard",
    "LinkedInJobDetails",
    "LinkedInSearchSource",
    "PageProblem",
    "PageProblemKind",
    "classify_page",
    "parse_job_page",
    "parse_search_page",
]

RESULTS_PER_PAGE = 25
JD_FETCHED_EXTRA = "jd_fetched"
EASY_APPLY_EXTRA = "easy_apply"

_JOB_ID_ATTRS = ("data-entity-urn", "data-job-id", "data-occludable-job-id")
_URN = re.compile(r"jobPosting:(\d{6,})")
_VIEW = re.compile(r"/jobs/view/(?:[^/?#]*?-)?(\d{6,})")
_TITLE = (
    ".base-search-card__title, .job-card-list__title, .job-card-list__title--link, "
    ".job-card-container__link, h3"
)
_COMPANY = (
    ".base-search-card__subtitle, .job-card-container__primary-description, "
    ".artdeco-entity-lockup__subtitle, .job-card-container__company-name, h4"
)
_LOCATION = (
    ".job-search-card__location, .job-card-container__metadata-item, "
    ".artdeco-entity-lockup__caption"
)
_DESCRIPTION = (
    ".show-more-less-html__markup, .description__text, #job-details, "
    ".jobs-description__content, .jobs-box__html-content"
)
_EXPERIENCE_LEVELS = {
    Level.INTERN: "1",
    Level.NEW_GRAD: "2",
    Level.SDE_1: "2",
    Level.SDE_2: "3",
    Level.SDE_3: "4",
    Level.SENIOR: "4",
    Level.STAFF: "4",
    Level.PRINCIPAL: "5",
}

_WARNING_URL = re.compile(r"/(?:checkpoint|challenge|uas/consumer-captcha)", re.IGNORECASE)
_SIGN_IN_URL = re.compile(r"/(?:authwall|login|uas/login|signup)", re.IGNORECASE)
_WARNING_TEXT = re.compile(
    r"\b(?:unusual activity|account (?:has been |is )?(?:temporarily )?restricted|"
    r"we(?:'ve| have) restricted your account|quick security check|security verification|"
    r"verify (?:that )?you(?:'re| are) (?:a )?human|captcha|your account has been suspended)\b",
    re.IGNORECASE,
)
_SIGN_IN_TEXT = re.compile(
    r"\b(?:sign in to (?:view|see)|join (?:now )?to see|sign in to continue|join linkedin)\b",
    re.IGNORECASE,
)
_OFFSITE_APPLY = (
    "a[href*='externalApply']",
    "a.jobs-apply-button[data-apply-type='offsite'][href]",
    "a.apply-button--offsite[href]",
    "a.apply-button[href]",
    "[data-apply-url]",
)
"""Off-site "Apply" controls of a job page, most specific first (B1): the guest page's
``externalApply`` redirect, the top card's off-site apply link, and older layouts."""
_CLOSED_TEXT = re.compile(r"\bno longer accepting applications\b", re.IGNORECASE)
_EASY_APPLY = re.compile(r"\beasy apply\b", re.IGNORECASE)


class PageProblemKind(StrEnum):
    """What is wrong with a fetched LinkedIn page."""

    ACCOUNT_WARNING = "account_warning"
    SIGN_IN_REQUIRED = "sign_in_required"
    RATE_LIMITED = "rate_limited"
    SERVER_ERROR = "server_error"


@dataclass(frozen=True, slots=True)
class PageProblem:
    """A page that must not be used (S7, BF5)."""

    kind: PageProblemKind
    detail: str


def classify_page(page: FetchedPage, *, has_content: bool) -> PageProblem | None:
    """Recognise warning, sign-in and rate-limit pages (S7, BF5).

    Page text is only checked when the expected content (cards or a JD) is missing, so
    a JD that happens to mention "security verification" is not mistaken for a warning.
    """
    if _WARNING_URL.search(page.url):
        return PageProblem(PageProblemKind.ACCOUNT_WARNING, f"security check page ({page.url})")
    if page.status in {429, 999}:
        return PageProblem(PageProblemKind.RATE_LIMITED, f"HTTP {page.status}")
    if page.status in {401, 403} or _SIGN_IN_URL.search(page.url):
        return PageProblem(PageProblemKind.SIGN_IN_REQUIRED, f"sign-in wall (HTTP {page.status})")
    if page.status >= 500:
        return PageProblem(PageProblemKind.SERVER_ERROR, f"HTTP {page.status}")
    if has_content:
        return None
    text = html_to_text(page.html)[:20_000]
    warning = _WARNING_TEXT.search(text)
    if warning:
        return PageProblem(PageProblemKind.ACCOUNT_WARNING, f"warning page: '{warning.group(0)}'")
    sign_in = _SIGN_IN_TEXT.search(text)
    if sign_in:
        return PageProblem(PageProblemKind.SIGN_IN_REQUIRED, f"sign-in wall: '{sign_in.group(0)}'")
    return None


# --------------------------------------------------------------------------- parsing


@dataclass(frozen=True, slots=True)
class LinkedInCard:
    """One search-result card."""

    job_id: str
    title: str
    company: str
    location: str
    url: str
    posted: str = ""
    easy_apply: bool = False
    reposted: bool = False


@dataclass(frozen=True, slots=True)
class LinkedInJobDetails:
    """What a job page adds to a card (A3)."""

    description: str
    easy_apply: bool
    apply_url: str | None
    closed: bool
    seniority: str | None
    employment_type: str | None
    salary_text: str
    title: str
    company: str
    location: str
    posted: str


def _attr(tag: Tag, name: str) -> str:
    value = tag.get(name)
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    return " ".join(value)


def _text_of(root: Tag, selector: str) -> str:
    found = root.select_one(selector)
    return found.get_text(" ", strip=True) if found is not None else ""


def _job_id(tag: Tag) -> str | None:
    for name in _JOB_ID_ATTRS:
        value = _attr(tag, name)
        if not value:
            continue
        match = _URN.search(value)
        if match:
            return match.group(1)
        if value.isdigit() and len(value) >= 6:
            return value
    link = tag.select_one("a[href*='/jobs/view/']")
    if link is not None:
        match = _VIEW.search(_attr(link, "href"))
        if match:
            return match.group(1)
    return None


def _card_url(tag: Tag, job_id: str, base_url: str) -> str:
    for link in tag.select("a[href]"):
        href = _attr(link, "href")
        if _VIEW.search(href):
            return href if href.startswith("http") else f"{base_url}{href}"
    return f"{base_url}/jobs/view/{job_id}/"


def parse_search_page(
    html: str, *, base_url: str = "https://www.linkedin.com"
) -> list[LinkedInCard]:
    """Cards on a LinkedIn search-results page, in page order, one per job ID."""
    soup = BeautifulSoup(html, "lxml")
    selector = ", ".join(f"[{name}]" for name in _JOB_ID_ATTRS)
    cards: dict[str, LinkedInCard] = {}
    for tag in soup.select(selector):
        job_id = _job_id(tag)
        if job_id is None or job_id in cards:
            continue
        title, company = _text_of(tag, _TITLE), _text_of(tag, _COMPANY)
        if not title or not company:
            continue
        time_tag = tag.select_one("time")
        posted = ""
        if time_tag is not None:
            posted = _attr(time_tag, "datetime") or time_tag.get_text(" ", strip=True)
        text = tag.get_text(" ", strip=True)
        cards[job_id] = LinkedInCard(
            job_id=job_id,
            title=title,
            company=company,
            location=_text_of(tag, _LOCATION),
            url=_card_url(tag, job_id, base_url.rstrip("/")),
            posted=posted,
            easy_apply=bool(_EASY_APPLY.search(text)),
            reposted=bool(re.search(r"\breposted\b", text, re.IGNORECASE)),
        )
    return list(cards.values())


def _apply_url(soup: BeautifulSoup) -> str | None:
    """The off-site apply URL (B1), unwrapped from LinkedIn's redirect; absolute http(s)
    links only, so a relative or script link never becomes an apply route."""
    code = soup.select_one("code#applyUrl")
    if code is not None:
        raw = code.string or code.get_text()
        match = re.search(r"https?://[^\"'\s<>]+", str(raw))
        if match:
            return unwrap_redirect(match.group(0).replace("&amp;", "&"))
    for selector in _OFFSITE_APPLY:
        for tag in soup.select(selector):
            href = (_attr(tag, "href") or _attr(tag, "data-apply-url")).strip()
            if href.lower().startswith(("http://", "https://")):
                return unwrap_redirect(href)
    return None


def _criteria(soup: BeautifulSoup) -> dict[str, str]:
    out: dict[str, str] = {}
    for item in soup.select("li.description__job-criteria-item"):
        header, value = _text_of(item, "h3"), _text_of(item, "span")
        if header and value:
            out[header.lower()] = value
    return out


def parse_job_page(html: str) -> LinkedInJobDetails:
    """The JD, apply route and criteria of a LinkedIn job page (A3)."""
    soup = BeautifulSoup(html, "lxml")
    description_tag = soup.select_one(_DESCRIPTION)
    description = html_to_text(str(description_tag)) if description_tag is not None else ""
    buttons = " ".join(t.get_text(" ", strip=True) for t in soup.select("button, a"))
    criteria = _criteria(soup)
    page_text = soup.get_text(" ", strip=True)
    salary_tag = soup.select_one(".salary, .compensation__salary")
    return LinkedInJobDetails(
        description=description,
        easy_apply=bool(_EASY_APPLY.search(buttons)),
        apply_url=_apply_url(soup),
        closed=bool(_CLOSED_TEXT.search(page_text)),
        seniority=criteria.get("seniority level"),
        employment_type=criteria.get("employment type"),
        salary_text=salary_tag.get_text(" ", strip=True) if salary_tag is not None else "",
        title=_text_of(
            soup, ".top-card-layout__title, .job-details-jobs-unified-top-card__job-title, h1"
        ),
        company=_text_of(
            soup, ".topcard__org-name-link, .job-details-jobs-unified-top-card__company-name"
        ),
        location=_text_of(
            soup, ".topcard__flavor--bullet, .job-details-jobs-unified-top-card__bullet"
        ),
        posted=_text_of(soup, ".posted-time-ago__text"),
    )


# --------------------------------------------------------------------------- source


class LinkedInSearchSource:
    """LinkedIn job search within the shared action budget (A1, S1). Implements
    ``SourceAdapter`` and ``JdEnricher``."""

    name = "linkedin_search"
    kind = SourceKind.LINKEDIN_SEARCH
    contract_version = CONTRACT_VERSION

    def __init__(
        self,
        fetcher: PageFetcher,
        *,
        base_url: str = "https://www.linkedin.com",
        allowed_hosts: Sequence[str] = ("linkedin.com",),
        resolver: LocationResolver | None = None,
        pacing_seconds: float = 4.0,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self._fetcher = fetcher
        self._base = base_url.rstrip("/")
        self._allowed = tuple(allowed_hosts)
        self._resolver = resolver or LocationResolver()
        self._pacing = pacing_seconds
        self._sleep = sleep
        self._actions = 0

    # ----------------------------------------------------------------- urls

    def search_url(self, query: SearchQuery, location: str, page: int) -> str:
        """The results URL for one page; uses LinkedIn's own filters (LOC6)."""
        keywords = " OR ".join(f'"{k}"' if " " in k else k for k in query.keywords)
        params: dict[str, str] = {"keywords": keywords, "sortBy": "DD"}
        if location:
            params["location"] = location
        if query.recency_days:
            params["f_TPR"] = f"r{query.recency_days * 86400}"
        if query.remote is True:
            params["f_WT"] = "2"
        levels = sorted({_EXPERIENCE_LEVELS[lv] for lv in query.levels})
        if levels:
            params["f_E"] = ",".join(levels)
        if page:
            params["start"] = str(page * RESULTS_PER_PAGE)
        return f"{self._base}/jobs/search/?{urlencode(params)}"

    def job_url(self, job_id: str) -> str:
        """The job page URL."""
        return f"{self._base}/jobs/view/{job_id}/"

    def _pinned(self, url: str) -> None:
        host = host_of(url)
        if not any(host_matches(host, allowed) for allowed in self._allowed):
            raise DomainNotAllowed(host)

    async def _load(self, url: str, ctx: SourceContext) -> FetchedPage:
        """Guard, charge the budget, pace, then fetch (S1, H7). Charging comes first.

        A page that redirected off the pinned hosts is discarded unread (S3).
        """
        self._pinned(url)
        await ensure_running(ctx.policy, ctx.member_id)
        await charge_linkedin(ctx)
        if self._actions:
            await self._sleep(self._pacing)
        self._actions += 1
        page = await self._fetcher.fetch(url)
        landed = host_of(page.url)
        if not any(host_matches(landed, allowed) for allowed in self._allowed):
            msg = f"redirected off the pinned hosts to {landed!r}; page not read"
            raise FetchError(msg)
        return page

    # ----------------------------------------------------------------- discover

    def _plan(self, query: SearchQuery) -> list[tuple[str, int]]:
        """``query.pages`` page loads in total, round-robin over the locations (A2)."""
        locations = query.locations or [""]
        plan = [(loc, page) for page in range(query.pages) for loc in locations]
        return plan[: query.pages]

    async def discover(self, query: SearchQuery, ctx: SourceContext) -> DiscoveryResult:
        """Read result pages within the budget; never raises for blocks (BF16, S1)."""
        if not query.keywords:
            return DiscoveryResult(
                source=self.name, status=DiscoveryStatus.ZERO_RESULTS, detail="no keywords"
            )
        cards: dict[str, JobPosting] = {}
        actions = pages = 0
        exhausted: set[str] = set()
        status: DiscoveryStatus | None = None
        detail = ""
        for location, page in self._plan(query):
            if location in exhausted:
                continue
            url = self.search_url(query, location, page)
            try:
                fetched = await self._load(url, ctx)
            except LinkedInBudgetRefused as exc:
                status, detail = DiscoveryStatus.BUDGET_EXHAUSTED, exc.message
                break
            except FetchError as exc:
                status, detail = DiscoveryStatus.ERROR, str(exc)
                break
            actions += 1
            found = parse_search_page(fetched.html, base_url=self._base)
            problem = classify_page(fetched, has_content=bool(found))
            if problem is not None:
                status, detail = await self._handle_problem(problem, ctx)
                break
            pages += 1
            if len(found) < RESULTS_PER_PAGE:
                exhausted.add(location)
            for card in found:
                cards.setdefault(card.job_id, self._card_posting(card, ctx.now))
        postings = list(cards.values())
        if status is None:
            status = DiscoveryStatus.OK if postings else DiscoveryStatus.ZERO_RESULTS
        if status is DiscoveryStatus.ZERO_RESULTS:
            postings = []
        return DiscoveryResult(
            source=self.name,
            status=status,
            postings=postings,
            pages_fetched=pages,
            actions_used=actions,
            detail=detail,
        )

    async def _handle_problem(
        self, problem: PageProblem, ctx: SourceContext
    ) -> tuple[DiscoveryStatus, str]:
        if problem.kind is PageProblemKind.ACCOUNT_WARNING:
            await pause_linkedin(ctx.policy, ctx.member_id, problem.detail)
            return DiscoveryStatus.BLOCKED, f"account_warning: {problem.detail}"
        if problem.kind is PageProblemKind.SERVER_ERROR:
            return DiscoveryStatus.ERROR, problem.detail
        return DiscoveryStatus.BLOCKED, f"{problem.kind.value}: {problem.detail}"

    def _card_posting(self, card: LinkedInCard, now: datetime) -> JobPosting:
        posted = to_aware_datetime(card.posted) or parse_relative_age(card.posted, now)
        extras = {
            LINKEDIN_JOB_ID: card.job_id,
            JD_FETCHED_EXTRA: "false",
            EASY_APPLY_EXTRA: "true" if card.easy_apply else "false",
        }
        if card.reposted:
            extras[REPOSTED_EXTRA] = "true"
        url = self.job_url(card.job_id)
        return JobPosting.model_validate(
            {
                "title": card.title[:512],
                "company": card.company[:512],
                "locations": self._resolver.parse(card.location) if card.location else [],
                "apply_route": ApplyRoute(
                    kind=(
                        ApplyRouteKind.LINKEDIN_EASY_APPLY
                        if card.easy_apply
                        else ApplyRouteKind.UNKNOWN
                    ),
                    url=url,
                    portal=PortalKind.LINKEDIN,
                ),
                "source_refs": [
                    SourceRef(
                        source=SourceKind.LINKEDIN_SEARCH,
                        source_job_id=card.job_id,
                        url=url,
                        seen_at=now,
                    )
                ],
                "posted_at": posted,
                "extras": extras,
            }
        )

    # ----------------------------------------------------------------- enrich (A3)

    def can_enrich(self, posting: JobPosting) -> bool:
        """True for any posting with a LinkedIn job ID (search cards, alert emails)."""
        return any(key.startswith("linkedin:") for key in platform_keys(posting))

    async def enrich(self, posting: JobPosting, ctx: SourceContext) -> JobPosting:
        """Open the job page (one charged action) and add the JD and apply route (A3).

        Raises :class:`LinkedInBudgetRefused` when the budget is spent (nothing fetched),
        :class:`AccountHealthWarning` after pausing the LinkedIn modules (S7),
        :class:`Blocked` on a sign-in wall or rate limit, :class:`AdapterError` otherwise.
        """
        key = next(k for k in sorted(platform_keys(posting)) if k.startswith("linkedin:"))
        job_id = key.split(":", 1)[1]
        url = self.job_url(job_id)
        try:
            fetched = await self._load(url, ctx)
        except FetchError as exc:
            raise AdapterError(self.name, FailureKind.RETRIABLE, str(exc)) from exc
        details = parse_job_page(fetched.html)
        problem = classify_page(fetched, has_content=bool(details.description))
        if problem is not None:
            if problem.kind is PageProblemKind.ACCOUNT_WARNING:
                await pause_linkedin(ctx.policy, ctx.member_id, problem.detail)
                raise AccountHealthWarning("linkedin", problem.detail)
            if problem.kind is PageProblemKind.SERVER_ERROR:
                raise AdapterError(self.name, FailureKind.RETRIABLE, problem.detail)
            reason = (
                ParkReason.SIGN_IN_REQUIRED
                if problem.kind is PageProblemKind.SIGN_IN_REQUIRED
                else ParkReason.BOT_WALL
            )
            raise Blocked(reason, problem.detail)
        return self._enriched(posting, details, job_id, url)

    def _enriched(
        self, posting: JobPosting, details: LinkedInJobDetails, job_id: str, url: str
    ) -> JobPosting:
        data: dict[str, Any] = posting.model_dump()
        data["description"] = details.description or posting.description
        if details.easy_apply:
            route = ApplyRoute(
                kind=ApplyRouteKind.LINKEDIN_EASY_APPLY, url=url, portal=PortalKind.LINKEDIN
            )
        elif details.apply_url:
            route = ApplyRoute(
                kind=ApplyRouteKind.EXTERNAL_PORTAL,
                url=details.apply_url,
                portal=detect_portal(details.apply_url),
            )
        else:
            route = posting.apply_route
        data["apply_route"] = route.model_dump()
        if not posting.locations and details.location:
            data["locations"] = [loc.model_dump() for loc in self._resolver.parse(details.location)]
        data["seniority"] = posting.seniority or details.seniority
        data["employment_type"] = posting.employment_type or details.employment_type
        if posting.salary is None and details.salary_text:
            salary = parse_salary(details.salary_text, source=SalarySource.DIRECT)
            data["salary"] = salary.model_dump() if salary else None
        extras = dict(posting.extras)
        extras.update(
            {
                LINKEDIN_JOB_ID: job_id,
                JD_FETCHED_EXTRA: "true",
                EASY_APPLY_EXTRA: "true" if details.easy_apply else "false",
            }
        )
        if details.closed:
            extras[CLOSED_EXTRA] = "true"
        data["extras"] = extras
        return JobPosting.model_validate(data)
