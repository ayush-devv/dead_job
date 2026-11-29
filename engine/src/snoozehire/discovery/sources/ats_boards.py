"""Public ATS job-board APIs for target companies (BF22, X1).

Greenhouse, Lever and Ashby publish every open job of a company as JSON, with no login,
no LLM call and no LinkedIn risk. A search lists companies as board specs:

* ``greenhouse:acme``, ``lever:acme``, ``ashby:acme`` (provider and board token), or
* a board URL: ``https://boards.greenhouse.io/acme``, ``https://jobs.lever.co/acme``,
  ``https://jobs.ashbyhq.com/acme``;
* optionally ``=Display Name`` at the end to name the company ("lever:acme=Acme Corp").

Jobs are kept when their title contains one of the search keywords; location and every
other rule are left to screening (LOC6). The API base URLs are injectable so tests point
them at a local server.
"""

from __future__ import annotations

import asyncio
import html
import re
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import cast
from urllib.parse import urlsplit

import httpx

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
    PortalKind,
    Salary,
    SalaryInterval,
    SalarySource,
    SourceKind,
    SourceRef,
    WorkMode,
    normalize_title,
)
from snoozehire.screening.locations import LocationResolver
from snoozehire.screening.salary import parse_salary

from ..guard import SourceBudgetRefused, charge_source, ensure_running
from ..normalize import host_matches, host_of, html_to_text, to_aware_datetime

__all__ = ["AtsBoardSource", "AtsProvider", "BoardSpec", "parse_board_spec", "source_name"]


class AtsProvider(StrEnum):
    """Supported public board APIs (BF22)."""

    GREENHOUSE = "greenhouse"
    LEVER = "lever"
    ASHBY = "ashby"


def source_name(provider: AtsProvider) -> str:
    """The per-source budget key of one provider's API (S1): ``ats_<provider>``."""
    return f"ats_{provider.value}"


_PORTALS = {
    AtsProvider.GREENHOUSE: PortalKind.GREENHOUSE,
    AtsProvider.LEVER: PortalKind.LEVER,
    AtsProvider.ASHBY: PortalKind.ASHBY,
}
_URL_HOSTS: tuple[tuple[str, AtsProvider], ...] = (
    ("greenhouse.io", AtsProvider.GREENHOUSE),
    ("lever.co", AtsProvider.LEVER),
    ("ashbyhq.com", AtsProvider.ASHBY),
)
_TOKEN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,99}$")

type JsonObject = dict[str, object]


@dataclass(frozen=True, slots=True)
class BoardSpec:
    """One company board: provider, token and display name."""

    provider: AtsProvider
    token: str
    display_name: str | None = None

    @property
    def company(self) -> str:
        """The company name to show: the given name, else the token title-cased."""
        return self.display_name or re.sub(r"[-_.]+", " ", self.token).strip().title()


def parse_board_spec(spec: str) -> BoardSpec | None:
    """Parse ``provider:token[=Name]`` or a board URL; None when unsupported."""
    text, _, name = spec.strip().partition("=")
    display = name.strip() or None
    text = text.strip()
    if text.startswith(("http://", "https://")):
        host = host_of(text)
        provider = next((p for d, p in _URL_HOSTS if host_matches(host, d)), None)
        segments = [s for s in urlsplit(text).path.split("/") if s]
        if provider is None or not segments:
            return None
        token = segments[0]
    else:
        prefix, sep, token = text.partition(":")
        if not sep:
            return None
        try:
            provider = AtsProvider(prefix.strip().lower())
        except ValueError:
            return None
        token = token.strip()
    if not _TOKEN.fullmatch(token):
        return None
    return BoardSpec(provider=provider, token=token, display_name=display)


def _title_matches(title: str, keywords: Sequence[str]) -> bool:
    if not keywords:
        return True
    words = set(normalize_title(title).split())
    return any(set(normalize_title(k).split()) <= words for k in keywords if k.strip())


def _str(value: object) -> str:
    return value.strip() if isinstance(value, str) else ""


def _obj(value: object) -> JsonObject:
    return cast("JsonObject", value) if isinstance(value, dict) else {}


def _list(value: object) -> list[object]:
    return cast("list[object]", value) if isinstance(value, list) else []


class _BoardFailure(Exception):
    def __init__(self, message: str, *, blocked: bool = False) -> None:
        super().__init__(message)
        self.blocked = blocked


class AtsBoardSource:
    """Greenhouse, Lever and Ashby public boards (BF22). Implements ``SourceAdapter``."""

    name = "ats_board_api"
    kind = SourceKind.ATS_BOARD_API
    contract_version = CONTRACT_VERSION

    def __init__(
        self,
        client: httpx.AsyncClient,
        *,
        greenhouse_base: str = "https://boards-api.greenhouse.io",
        lever_base: str = "https://api.lever.co",
        ashby_base: str = "https://api.ashbyhq.com",
        resolver: LocationResolver | None = None,
        pacing_seconds: float = 1.0,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self._client = client
        self._bases: Mapping[AtsProvider, str] = {
            AtsProvider.GREENHOUSE: greenhouse_base.rstrip("/"),
            AtsProvider.LEVER: lever_base.rstrip("/"),
            AtsProvider.ASHBY: ashby_base.rstrip("/"),
        }
        self._resolver = resolver or LocationResolver()
        self._pacing = pacing_seconds
        self._sleep = sleep

    # ----------------------------------------------------------------- http

    async def _get_json(self, url: str, ctx: SourceContext, provider: AtsProvider) -> object:
        """GET one API URL after charging it to the provider's daily budget (S1)."""
        await charge_source(ctx, source_name(provider))
        try:
            response = await self._client.get(url, headers={"Accept": "application/json"})
        except httpx.HTTPError as exc:
            raise _BoardFailure(f"{type(exc).__name__}: {exc}") from exc
        if response.status_code in {401, 403, 429}:
            raise _BoardFailure(f"HTTP {response.status_code}", blocked=True)
        if response.status_code == 404:
            raise _BoardFailure("board not found (HTTP 404)")
        if response.status_code >= 400:
            raise _BoardFailure(f"HTTP {response.status_code}")
        try:
            return cast("object", response.json())
        except ValueError as exc:
            raise _BoardFailure("the board did not return JSON") from exc

    async def _fetch(self, spec: BoardSpec, ctx: SourceContext) -> list[JsonObject]:
        base, provider = self._bases[spec.provider], spec.provider
        if provider is AtsProvider.GREENHOUSE:
            url = f"{base}/v1/boards/{spec.token}/jobs?content=true"
            body = _obj(await self._get_json(url, ctx, provider))
            return [_obj(j) for j in _list(body.get("jobs"))]
        if provider is AtsProvider.LEVER:
            url = f"{base}/v0/postings/{spec.token}?mode=json"
            return [_obj(j) for j in _list(await self._get_json(url, ctx, provider))]
        url = f"{base}/posting-api/job-board/{spec.token}?includeCompensation=true"
        body = _obj(await self._get_json(url, ctx, provider))
        return [_obj(j) for j in _list(body.get("jobs"))]

    async def _company_name(self, spec: BoardSpec, ctx: SourceContext) -> str:
        if spec.display_name or spec.provider is not AtsProvider.GREENHOUSE:
            return spec.company
        url = f"{self._bases[spec.provider]}/v1/boards/{spec.token}"
        try:
            body = _obj(await self._get_json(url, ctx, spec.provider))
        except _BoardFailure:
            return spec.company
        return _str(body.get("name")) or spec.company

    # ----------------------------------------------------------------- discover

    async def discover(self, query: SearchQuery, ctx: SourceContext) -> DiscoveryResult:
        """Read every listed board; never raises for blocks or board errors (BF16)."""
        specs: list[BoardSpec] = []
        notes: list[str] = []
        for raw in query.companies:
            spec = parse_board_spec(raw)
            if spec is None:
                notes.append(f"unsupported board spec {raw!r}")
            else:
                specs.append(spec)
        postings: list[JobPosting] = []
        blocked = errors = fetched = 0
        exhausted: set[AtsProvider] = set()
        requested = False
        for spec in specs:
            await ensure_running(ctx.policy, ctx.member_id)
            if spec.provider in exhausted:
                continue  # S1: this provider's budget for today is spent
            if requested:
                await self._sleep(self._pacing)
            label = f"{spec.provider.value}:{spec.token}"
            requested = True
            try:
                jobs = await self._fetch(spec, ctx)
            except SourceBudgetRefused as exc:
                exhausted.add(spec.provider)
                notes.append(exc.message)
                continue
            except _BoardFailure as exc:
                notes.append(f"{label}: {'blocked, ' if exc.blocked else ''}{exc}")
                blocked += exc.blocked
                errors += not exc.blocked
                continue
            try:
                company = await self._company_name(spec, ctx)
            except SourceBudgetRefused as exc:
                # The jobs are already fetched: keep them under the board's own name.
                exhausted.add(spec.provider)
                notes.append(exc.message)
                company = spec.company
            fetched += 1
            for job in jobs:
                posting = self._to_posting(spec, company, job, ctx.now)
                if posting is not None and _title_matches(posting.title, query.keywords):
                    postings.append(posting)
        if exhausted:
            # S1: a provider's daily budget stopped part of the run; what was found is kept.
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
            pages_fetched=fetched,
            detail="; ".join(notes),
        )

    # ----------------------------------------------------------------- mapping

    def _to_posting(
        self, spec: BoardSpec, company: str, job: JsonObject, now: datetime
    ) -> JobPosting | None:
        if spec.provider is AtsProvider.GREENHOUSE:
            fields = self._greenhouse(job)
        elif spec.provider is AtsProvider.LEVER:
            fields = self._lever(job)
        else:
            fields = self._ashby(job)
        if fields is None:
            return None
        job_id, title, url, raw_locations, remote, description, posted, extra = fields
        locations: list[Location] = []
        for raw in raw_locations:
            locations.extend(self._resolver.parse(raw))
        if remote:
            locations = [loc.model_copy(update={"remote": True}) for loc in locations] or [
                Location(raw="Remote", remote=True)
            ]
        stated_mode = extra.pop("work_mode", WorkMode.UNKNOWN)
        data: dict[str, object] = {
            "title": title[:512],
            "company": company[:512],
            "locations": locations,
            "work_mode": WorkMode.REMOTE if remote else stated_mode,
            "description": description,
            "apply_route": ApplyRoute(
                kind=ApplyRouteKind.EXTERNAL_PORTAL, url=url, portal=_PORTALS[spec.provider]
            ),
            "source_refs": [
                SourceRef(
                    source=SourceKind.ATS_BOARD_API,
                    source_job_id=f"{spec.provider.value}:{spec.token}:{job_id}"[:256],
                    url=url,
                    seen_at=now,
                )
            ],
            "posted_at": posted,
            "extras": {"board": f"{spec.provider.value}:{spec.token}"},
            **extra,
        }
        if data.get("salary") is None and description:
            data["salary"] = parse_salary(description)
        return JobPosting.model_validate(data)

    @staticmethod
    def _greenhouse(
        job: JsonObject,
    ) -> tuple[str, str, str, list[str], bool, str, datetime | None, dict[str, object]] | None:
        job_id, title, url = (
            str(job.get("id") or ""),
            _str(job.get("title")),
            _str(job.get("absolute_url")),
        )
        if not job_id or not title or not url:
            return None
        raw = [_str(_obj(job.get("location")).get("name"))]
        raw += [
            _str(_obj(o).get("location")) or _str(_obj(o).get("name"))
            for o in _list(job.get("offices"))
        ]
        names = [r for r in dict.fromkeys(raw) if r]
        remote = any(re.search(r"\bremote\b", n, re.IGNORECASE) for n in names)
        description = html_to_text(html.unescape(_str(job.get("content"))))
        posted = to_aware_datetime(job.get("first_published") or job.get("updated_at"))
        extra: dict[str, object] = {}
        requisition = _str(job.get("requisition_id"))
        if requisition:
            extra["requisition_id"] = requisition[:256]
        return job_id, title, url, names, remote, description, posted, extra

    @staticmethod
    def _lever(
        job: JsonObject,
    ) -> tuple[str, str, str, list[str], bool, str, datetime | None, dict[str, object]] | None:
        job_id, title = _str(job.get("id")), _str(job.get("text"))
        url = _str(job.get("hostedUrl")) or _str(job.get("applyUrl"))
        if not job_id or not title or not url:
            return None
        categories = _obj(job.get("categories"))
        names = [_str(categories.get("location"))]
        names += [_str(x) for x in _list(categories.get("allLocations"))]
        names = [n for n in dict.fromkeys(names) if n]
        workplace = _str(job.get("workplaceType")).lower()
        parts = [_str(job.get("descriptionPlain")) or html_to_text(_str(job.get("description")))]
        for item in _list(job.get("lists")):
            entry = _obj(item)
            parts.append(_str(entry.get("text")))
            parts.append(html_to_text(_str(entry.get("content"))))
        parts.append(_str(job.get("additionalPlain")))
        extra: dict[str, object] = {}
        if workplace == "hybrid":
            extra["work_mode"] = WorkMode.HYBRID
        elif workplace == "onsite":
            extra["work_mode"] = WorkMode.ONSITE
        commitment = _str(categories.get("commitment"))
        if commitment:
            extra["employment_type"] = commitment
        salary = _lever_salary(_obj(job.get("salaryRange")))
        if salary is not None:
            extra["salary"] = salary
        description = "\n".join(p for p in parts if p)
        posted = to_aware_datetime(job.get("createdAt"))
        return job_id, title, url, names, workplace == "remote", description, posted, extra

    @staticmethod
    def _ashby(
        job: JsonObject,
    ) -> tuple[str, str, str, list[str], bool, str, datetime | None, dict[str, object]] | None:
        if job.get("isListed") is False:
            return None
        job_id, title = _str(job.get("id")), _str(job.get("title"))
        url = _str(job.get("jobUrl")) or _str(job.get("applyUrl"))
        if not job_id or not title or not url:
            return None
        names = [_str(job.get("location"))]
        names += [_str(_obj(s).get("location")) for s in _list(job.get("secondaryLocations"))]
        names = [n for n in dict.fromkeys(names) if n]
        workplace = _str(job.get("workplaceType")).lower()
        remote = job.get("isRemote") is True or workplace == "remote"
        description = _str(job.get("descriptionPlain")) or html_to_text(
            _str(job.get("descriptionHtml"))
        )
        extra: dict[str, object] = {}
        if workplace == "hybrid":
            extra["work_mode"] = WorkMode.HYBRID
        elif workplace == "onsite":
            extra["work_mode"] = WorkMode.ONSITE
        employment = _str(job.get("employmentType"))
        if employment:
            extra["employment_type"] = employment
        salary = _ashby_salary(_obj(job.get("compensation")))
        if salary is not None:
            extra["salary"] = salary
        posted = to_aware_datetime(job.get("publishedAt"))
        return job_id, title, url, names, remote, description, posted, extra


_LEVER_INTERVALS = {
    "per-year-salary": SalaryInterval.YEAR,
    "per-month-salary": SalaryInterval.MONTH,
    "per-week-salary": SalaryInterval.WEEK,
    "per-day-wage": SalaryInterval.DAY,
    "per-hour-wage": SalaryInterval.HOUR,
}
_ASHBY_INTERVALS = {
    "1 YEAR": SalaryInterval.YEAR,
    "1 MONTH": SalaryInterval.MONTH,
    "1 WEEK": SalaryInterval.WEEK,
    "1 DAY": SalaryInterval.DAY,
    "1 HOUR": SalaryInterval.HOUR,
}


def _amount(value: object) -> float | None:
    if isinstance(value, int | float) and not isinstance(value, bool) and value >= 0:
        return float(value)
    return None


def _salary(
    low: float | None, high: float | None, currency: str, interval: SalaryInterval
) -> Salary | None:
    if (low is None and high is None) or not re.fullmatch(r"[A-Z]{3}", currency):
        return None
    if low is not None and high is not None and low > high:
        low, high = high, low
    return Salary(
        min_amount=low,
        max_amount=high,
        currency=currency,
        interval=interval,
        source=SalarySource.DIRECT,
    )


def _lever_salary(salary: JsonObject) -> Salary | None:
    if not salary:
        return None
    interval = _LEVER_INTERVALS.get(_str(salary.get("interval")), SalaryInterval.YEAR)
    return _salary(
        _amount(salary.get("min")),
        _amount(salary.get("max")),
        _str(salary.get("currency")).upper(),
        interval,
    )


def _ashby_salary(compensation: JsonObject) -> Salary | None:
    for component in _list(compensation.get("summaryComponents")):
        entry = _obj(component)
        if _str(entry.get("compensationType")).lower() != "salary":
            continue
        interval = _ASHBY_INTERVALS.get(_str(entry.get("interval")).upper(), SalaryInterval.YEAR)
        return _salary(
            _amount(entry.get("minValue")),
            _amount(entry.get("maxValue")),
            _str(entry.get("currencyCode")).upper(),
            interval,
        )
    return None
