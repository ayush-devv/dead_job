"""Job boards through JobSpy, including Naukri (BF16, X1, S1).

One adapter per board (``jobspy_indeed``, ``jobspy_naukri``...), so each board reports
its own status and a block on one never hides results or zero results on another:

* rows found -> ``ok``;
* the board refused us (HTTP 403/429, "blocked", CAPTCHA) -> ``blocked``;
* any other failure -> ``error``;
* a clean empty answer -> ``zero_results``.

Rules this source keeps (requirements §5.3 non-goals):

* **No proxies**, ever: the ``proxies`` argument is never passed.
* **No LinkedIn** through JobSpy: LinkedIn discovery goes through the budgeted
  ``linkedin_search`` source (S1).
* **A daily budget per board** (S1): every scraper call is charged to the board's own
  ``source_requests_per_day`` counter (``jobspy_<site>``) through the policy layer
  first; once it is spent the search stops with ``budget_exhausted`` until the
  member's next local day, however many runs start.
* The scraped ``emails`` field is **dropped**: a scraper's harvested addresses are never
  an outreach list.
* The direct apply URL is kept (BF16); the board page goes into ``extras["board_url"]``.

The live scraper (:func:`run_jobspy`) reaches the real boards and only runs when a
member configures a JobSpy search; tests inject a fixture scraper.
"""

from __future__ import annotations

import asyncio
import hashlib
import importlib
import re
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import cast

from snoozehire.contracts.adapters import (
    CONTRACT_VERSION,
    DiscoveryResult,
    DiscoveryStatus,
    SearchQuery,
    SourceContext,
)
from snoozehire.contracts.jobs import (
    ApplyRoute,
    ApplyRouteKind,
    JobPosting,
    Location,
    Salary,
    SalaryInterval,
    SalarySource,
    SourceKind,
    SourceRef,
    WorkMode,
)
from snoozehire.screening.locations import LocationResolver
from snoozehire.screening.salary import parse_salary

from ..guard import SourceBudgetRefused, charge_source, ensure_running
from ..normalize import detect_portal, to_aware_datetime, unwrap_redirect
from ..pages import COUNTRIES_EXTRA

__all__ = [
    "JOBSPY_SITES",
    "JobSpyBoardSource",
    "JobSpyRequest",
    "JobSpyResponse",
    "JobSpyScraper",
    "default_sites",
    "is_blocked_message",
    "run_jobspy",
]

JOBSPY_SITES = frozenset(
    {
        "indeed",
        "naukri",
        "glassdoor",
        "google",
        "zip_recruiter",
        "bayt",
        "bdjobs",
        "hellowork",
        "seek",
    }
)
"""Boards this source may use. LinkedIn is deliberately absent (S1)."""

_SITE_COUNTRIES: Mapping[str, frozenset[str]] = {
    "naukri": frozenset({"IN"}),
    "zip_recruiter": frozenset({"US", "CA"}),
    "bayt": frozenset({"AE", "SA", "QA", "KW", "BH", "OM", "EG", "JO"}),
    "bdjobs": frozenset({"BD"}),
    "hellowork": frozenset({"FR"}),
    "seek": frozenset({"AU", "NZ", "SG", "MY", "HK", "TH", "ID", "PH"}),
}
"""Boards that only serve some countries; others serve any country."""

_JOBSPY_COUNTRY: Mapping[str, str] = {
    "IN": "india",
    "US": "usa",
    "GB": "uk",
    "IE": "ireland",
    "CA": "canada",
    "DE": "germany",
    "FR": "france",
    "NL": "netherlands",
    "ES": "spain",
    "PT": "portugal",
    "PL": "poland",
    "CH": "switzerland",
    "SE": "sweden",
    "SG": "singapore",
    "AE": "united arab emirates",
    "AU": "australia",
    "NZ": "new zealand",
    "JP": "japan",
}

_COUNTRY_SITES: Mapping[str, tuple[str, ...]] = {
    # Never Naukri by default: JobSpy reads it through Naukri's internal search API with a
    # signed header made to look like the site's own app. Naukri jobs come from the
    # member's own signed-in browser instead (the naukri_search source).
    "IN": ("indeed", "google"),
    "US": ("indeed", "zip_recruiter", "glassdoor", "google"),
    "CA": ("indeed", "zip_recruiter", "glassdoor", "google"),
    "GB": ("indeed", "glassdoor", "google"),
    "AU": ("indeed", "seek", "google"),
}
"""Country packs (ON4): the boards worth searching per country."""

_INTERVALS: Mapping[str, SalaryInterval] = {
    "yearly": SalaryInterval.YEAR,
    "monthly": SalaryInterval.MONTH,
    "weekly": SalaryInterval.WEEK,
    "daily": SalaryInterval.DAY,
    "hourly": SalaryInterval.HOUR,
}

_BLOCKED = re.compile(
    r"\b(?:403|429|blocked|captcha|forbidden|too many requests|rate.?limit|cloudflare|"
    r"access denied|unusual traffic)\b",
    re.IGNORECASE,
)


def is_blocked_message(message: str) -> bool:
    """True when a board's error text means it refused us, not that it found nothing."""
    return bool(_BLOCKED.search(message))


def default_sites(countries: Iterable[str]) -> list[str]:
    """Boards to search for the member's target countries (ON4 country packs)."""
    sites: list[str] = []
    for code in countries:
        sites.extend(_COUNTRY_SITES.get(code.upper(), ("indeed", "google")))
    return list(dict.fromkeys(sites)) or ["indeed", "google"]


@dataclass(frozen=True, slots=True)
class JobSpyRequest:
    """One JobSpy call: one board, one search term, one location."""

    site: str
    search_term: str
    location: str | None
    country: str | None
    is_remote: bool
    results_wanted: int
    hours_old: int | None
    fetch_description: bool = False

    @property
    def country_indeed(self) -> str | None:
        """JobSpy's country name for Indeed and Glassdoor."""
        return _JOBSPY_COUNTRY.get(self.country or "", None)


@dataclass(frozen=True, slots=True)
class JobSpyResponse:
    """JobSpy rows (as plain dicts) plus the board's error and warnings."""

    records: list[dict[str, object]]
    error: str | None = None
    warnings: tuple[str, ...] = ()


type JobSpyScraper = Callable[[JobSpyRequest], JobSpyResponse]
"""Runs one request synchronously (JobSpy is blocking); tests pass a fixture scraper."""


def run_jobspy(request: JobSpyRequest) -> JobSpyResponse:  # pragma: no cover - live only
    """Call the real JobSpy for one board. Never passes ``proxies`` (BF16, §5.3)."""
    module = importlib.import_module("jobspy")
    records_module = importlib.import_module("jobspy.records")
    frame: object = module.scrape_jobs(
        site_name=request.site,
        search_term=request.search_term,
        location=request.location,
        is_remote=request.is_remote,
        results_wanted=request.results_wanted,
        country_indeed=request.country_indeed or "usa",
        hours_old=request.hours_old,
        description_format="markdown",
        fetch_description=request.fetch_description,
        verbose=0,
    )
    fields = cast("list[str]", list(records_module.FIELDS))
    rows = cast("list[dict[str, object]]", records_module.records(frame, fields))
    attrs = cast("dict[str, object]", getattr(frame, "attrs", {}))
    errors = cast("dict[str, str]", attrs.get("errors") or {})
    warnings = cast("dict[str, list[str]]", attrs.get("warnings") or {})
    return JobSpyResponse(
        records=rows,
        error=errors.get(request.site),
        warnings=tuple(warnings.get(request.site, [])),
    )


def _text(value: object) -> str:
    return value.strip() if isinstance(value, str) else ""


def _number(value: object) -> float | None:
    if isinstance(value, int | float) and not isinstance(value, bool) and value == value:
        return float(value)
    return None


class JobSpyBoardSource:
    """One job board via JobSpy (BF16). Implements ``SourceAdapter``."""

    kind = SourceKind.JOBSPY
    contract_version = CONTRACT_VERSION

    def __init__(
        self,
        site: str,
        *,
        scraper: JobSpyScraper = run_jobspy,
        resolver: LocationResolver | None = None,
        results_per_page: int = 25,
        max_results: int = 100,
        max_calls: int = 6,
        pacing_seconds: float = 2.0,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        fetch_description: bool = False,
    ) -> None:
        site = site.strip().lower()
        if site == "linkedin":
            msg = "LinkedIn is searched by the budgeted linkedin_search source, not JobSpy (S1)"
            raise ValueError(msg)
        if site not in JOBSPY_SITES:
            msg = f"unsupported JobSpy board {site!r}; choose one of {sorted(JOBSPY_SITES)}"
            raise ValueError(msg)
        self.site = site
        self._scraper = scraper
        self._resolver = resolver or LocationResolver()
        self._per_page = results_per_page
        self._max_results = max_results
        self._max_calls = max_calls
        self._pacing = pacing_seconds
        self._sleep = sleep
        self._fetch_description = fetch_description

    @property
    def name(self) -> str:
        """``jobspy_<site>``."""
        return f"jobspy_{self.site}"

    # ----------------------------------------------------------------- planning

    def _country_for(self, location: str | None, fallback: Sequence[str]) -> str | None:
        if location:
            parsed = self._resolver.parse(location)
            country = next((p.country for p in parsed if p.country), None)
            if country:
                return country
        return fallback[0] if fallback else None

    def _plan(self, query: SearchQuery) -> list[JobSpyRequest]:
        countries = [c for c in query.extras.get(COUNTRIES_EXTRA, "").split(",") if c.strip()]
        allowed = _SITE_COUNTRIES.get(self.site)
        wanted = max(1, min(self._max_results, query.pages * self._per_page))
        hours = query.recency_hours or (query.recency_days * 24 if query.recency_days else None)
        plan: list[JobSpyRequest] = []
        for keyword in query.keywords:
            for location in query.locations or [None]:
                country = self._country_for(location, countries)
                if allowed is not None and country not in allowed:
                    continue
                plan.append(
                    JobSpyRequest(
                        site=self.site,
                        search_term=keyword,
                        location=location,
                        country=country,
                        is_remote=query.remote is True,
                        results_wanted=wanted,
                        hours_old=hours,
                        fetch_description=self._fetch_description,
                    )
                )
        return plan[: self._max_calls]

    # ----------------------------------------------------------------- discover

    async def discover(self, query: SearchQuery, ctx: SourceContext) -> DiscoveryResult:
        """Search this board; never raises for blocks or board errors (BF16)."""
        if not query.keywords:
            return DiscoveryResult(
                source=self.name,
                status=DiscoveryStatus.ZERO_RESULTS,
                detail="a board search needs keywords",
            )
        plan = self._plan(query)
        if not plan:
            return DiscoveryResult(
                source=self.name,
                status=DiscoveryStatus.ZERO_RESULTS,
                detail=f"{self.site} does not serve your target countries",
            )
        postings: dict[str, JobPosting] = {}
        blocked: list[str] = []
        errors: list[str] = []
        calls = 0
        exhausted = ""
        for request in plan:
            await ensure_running(ctx.policy, ctx.member_id)
            try:
                await charge_source(ctx, self.name)  # S1: this board's daily budget
            except SourceBudgetRefused as exc:
                exhausted = exc.message
                break
            if calls:
                await self._sleep(self._pacing)
            calls += 1
            try:
                response = await asyncio.to_thread(self._scraper, request)
            except Exception as exc:  # the board library failed; record, never crash the run
                message = f"{type(exc).__name__}: {exc}"
                (blocked if is_blocked_message(message) else errors).append(message)
                continue
            if response.error:
                bucket = blocked if is_blocked_message(response.error) else errors
                bucket.append(response.error)
            for record in response.records:
                posting = self._to_posting(record, request, ctx.now)
                if posting is not None:
                    key = posting.source_refs[0].source_job_id or posting.title
                    postings.setdefault(key, posting)
        return self._result(list(postings.values()), calls, blocked, errors, exhausted)

    def _result(
        self,
        postings: list[JobPosting],
        calls: int,
        blocked: list[str],
        errors: list[str],
        exhausted: str = "",
    ) -> DiscoveryResult:
        notes = [f"blocked: {m}" for m in blocked] + [f"error: {m}" for m in errors]
        if exhausted:
            notes.insert(0, exhausted)
        detail = "; ".join(dict.fromkeys(notes))
        if exhausted:
            # S1: the board's daily budget stopped the search; what was found is kept.
            status = DiscoveryStatus.BUDGET_EXHAUSTED
        elif postings:
            status = DiscoveryStatus.OK
        elif blocked:
            status = DiscoveryStatus.BLOCKED
        elif errors:
            status = DiscoveryStatus.ERROR
        else:
            status = DiscoveryStatus.ZERO_RESULTS
        return DiscoveryResult(
            source=self.name,
            status=status,
            postings=postings,
            pages_fetched=calls,
            detail=detail,
        )

    # ----------------------------------------------------------------- mapping

    def _salary(self, record: Mapping[str, object], country: str | None) -> Salary | None:
        low, high = _number(record.get("min_amount")), _number(record.get("max_amount"))
        currency = _text(record.get("currency")).upper()
        interval = _INTERVALS.get(_text(record.get("interval")).lower(), SalaryInterval.YEAR)
        source = (
            SalarySource.DESCRIPTION
            if _text(record.get("salary_source")) == "description"
            else SalarySource.DIRECT
        )
        if (low is not None or high is not None) and re.fullmatch(r"[A-Z]{3}", currency):
            if low is not None and high is not None and low > high:
                low, high = high, low
            return Salary(
                min_amount=low, max_amount=high, currency=currency, interval=interval, source=source
            )
        description = _text(record.get("description"))
        return parse_salary(description, country=country) if description else None

    def _locations(self, raw: str, country: str | None, remote: bool) -> list[Location]:
        locations = self._resolver.parse(raw, default_country=country) if raw else []
        if remote:
            locations = [loc.model_copy(update={"remote": True}) for loc in locations] or [
                Location(raw=raw or "Remote", country=country, remote=True)
            ]
        return locations

    def _to_posting(
        self, record: Mapping[str, object], request: JobSpyRequest, now: datetime
    ) -> JobPosting | None:
        title = _text(record.get("title"))[:512]
        company = _text(record.get("company"))[:512]
        board_url = _text(record.get("job_url"))
        if not title or not company or not board_url:
            return None
        direct = _text(record.get("job_url_direct"))
        apply_url = unwrap_redirect(direct) if direct else board_url
        remote = record.get("is_remote") is True
        job_id = _text(record.get("id")) or hashlib.sha256(board_url.encode()).hexdigest()[:16]
        extras = {"board": self.site, "board_url": board_url}
        company_url = _text(record.get("company_url"))
        if company_url:
            extras["company_url"] = company_url
        data: dict[str, object] = {
            "title": title,
            "company": company,
            "locations": self._locations(_text(record.get("location")), request.country, remote),
            "work_mode": WorkMode.REMOTE if remote else WorkMode.UNKNOWN,
            "description": _text(record.get("description")),
            "company_about": _text(record.get("company_description")) or None,
            "apply_route": ApplyRoute(
                kind=ApplyRouteKind.EXTERNAL_PORTAL,
                url=apply_url,
                portal=detect_portal(apply_url),
            ),
            "source_refs": [
                SourceRef(
                    source=SourceKind.JOBSPY,
                    source_job_id=f"{self.site}:{job_id}"[:256],
                    url=board_url,
                    seen_at=now,
                )
            ],
            "posted_at": to_aware_datetime(record.get("date_posted")),
            "salary": self._salary(record, request.country),
            "seniority": _text(record.get("job_level")) or None,
            "employment_type": _text(record.get("job_type")) or None,
            "extras": extras,
        }
        # record["emails"] is deliberately ignored (requirements §5.3).
        return JobPosting.model_validate(data)
