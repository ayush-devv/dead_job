"""Saved searches -> source queries, and the page-count suggestion (A1, A2, LOC6).

A2: the number of result pages per search is configurable and persistent. When a search
leaves ``pages`` unset, :func:`suggest_pages` derives it from the daily application cap
with the ``sizing.md`` §1 formula::

    pages = ceil(daily_cap / (25 * new_rate * eligible_rate))

spread over the enabled searches. More pages only spend LinkedIn budget on jobs the
cap will never let through.

LOC6: a query carries the member's target cities (or country names) as the source's own
location filter. Results are re-checked by screening anyway, because sources leak
out-of-area jobs.
"""

from __future__ import annotations

import math

from snoozehire.contracts.adapters import SearchQuery
from snoozehire.contracts.config import CapsConfig, SearchConfig, SnoozeHireConfig
from snoozehire.contracts.jobs import SourceKind
from snoozehire.screening.locations import LocationResolver

__all__ = [
    "COUNTRIES_EXTRA",
    "EASY_APPLY_ONLY",
    "ELIGIBLE_RATE",
    "FRESH_SOURCES",
    "FRESH_WINDOW_HOURS",
    "MAX_PAGES",
    "NEW_RATE",
    "RESULTS_PER_PAGE",
    "build_fresh_queries",
    "build_queries",
    "build_query",
    "fresh_searches",
    "suggest_pages",
]

RESULTS_PER_PAGE = 25
"""Listings per LinkedIn results page `[A]` (sizing §1)."""
NEW_RATE = 0.60
"""Share of listings not seen before `[A]` (sizing §1)."""
ELIGIBLE_RATE = 0.38
"""Share of new listings that pass screening `[E]` (sizing §1)."""
MAX_PAGES = 40
"""The config schema's upper bound for pages per search."""
COUNTRIES_EXTRA = "countries"
"""``SearchQuery.extras`` key: comma-separated ISO codes of the target countries."""

EASY_APPLY_ONLY = "easy_apply_only"
"""``SearchQuery.extras`` key: "true" for a LinkedIn search of Easy Apply jobs only."""


def suggest_pages(
    caps: CapsConfig,
    *,
    searches: int = 1,
    results_per_page: int = RESULTS_PER_PAGE,
    new_rate: float = NEW_RATE,
    eligible_rate: float = ELIGIBLE_RATE,
) -> int:
    """Pages per search suggested from the daily application cap (A2, sizing §1).

    With the defaults (25 applications a day) the total is ``ceil(25 / 5.7) = 5`` pages,
    divided over ``searches`` and rounded up; always between 1 and 40.
    """
    if results_per_page <= 0 or new_rate <= 0 or eligible_rate <= 0:
        msg = "results_per_page, new_rate and eligible_rate must be positive"
        raise ValueError(msg)
    if caps.applications_per_day <= 0:
        return 1
    total = math.ceil(caps.applications_per_day / (results_per_page * new_rate * eligible_rate))
    per_search = math.ceil(total / max(searches, 1))
    return max(1, min(MAX_PAGES, per_search))


def _query_locations(
    search: SearchConfig, config: SnoozeHireConfig, resolver: LocationResolver
) -> list[str]:
    if search.locations:
        return list(search.locations)
    if config.locations.cities:
        return list(config.locations.cities)
    names = [resolver.country_name(code) for code in config.locations.countries]
    return [n for n in names if n]


def _target_countries(config: SnoozeHireConfig, resolver: LocationResolver) -> list[str]:
    if config.locations.countries:
        return list(config.locations.countries)
    return sorted(resolver.countries_of(config.locations.cities))


def build_query(
    search: SearchConfig,
    config: SnoozeHireConfig,
    *,
    search_count: int = 1,
    resolver: LocationResolver | None = None,
) -> SearchQuery:
    """Resolve one saved search into a :class:`SearchQuery` (A1, A2, LOC6)."""
    loc = resolver or LocationResolver.from_config(config.locations)
    pages = search.pages or suggest_pages(config.caps, searches=search_count)
    extras: dict[str, str] = {}
    countries = _target_countries(config, loc)
    if countries:
        extras[COUNTRIES_EXTRA] = ",".join(countries)
    if search.easy_apply:
        extras[EASY_APPLY_ONLY] = "true"
    return SearchQuery(
        name=search.name,
        keywords=list(search.keywords),
        locations=_query_locations(search, config, loc),
        remote=search.remote,
        recency_days=search.recency_days,
        levels=list(search.levels or config.screening.levels),
        pages=pages,
        companies=list(search.companies),
        extras=extras,
    )


def build_queries(config: SnoozeHireConfig) -> list[tuple[SearchConfig, SearchQuery]]:
    """Every enabled saved search with its query; pages are split over all of them."""
    enabled = [s for s in config.searches if s.enabled]
    resolver = LocationResolver.from_config(config.locations)
    return [
        (s, build_query(s, config, search_count=len(enabled), resolver=resolver)) for s in enabled
    ]


FRESH_SOURCES = frozenset(
    {SourceKind.LINKEDIN_SEARCH, SourceKind.NAUKRI_SEARCH, SourceKind.JOB_ALERT_EMAIL}
)
"""The searches the frequent fresh-jobs run repeats: the sites' own newest-first lists
and the alert emails. Board scrapers and company pages stay in the nightly run."""

FRESH_WINDOW_HOURS = 3
"""How far back each fresh-jobs run looks. Longer than the gap between runs, so a late
or skipped run misses nothing; jobs seen before are recognised and not read again."""


def fresh_searches(config: SnoozeHireConfig) -> list[SearchConfig]:
    """The member's enabled searches the fresh-jobs run repeats."""
    return [s for s in config.searches if s.enabled and s.source in FRESH_SOURCES]


def build_fresh_queries(config: SnoozeHireConfig) -> list[tuple[SearchConfig, SearchQuery]]:
    """The light, frequent search for jobs posted in the last few hours: the first page
    of each site's newest-first results (one page load per search), plus the alert
    emails. The full sweep (``recency_days``, more pages) stays in the nightly run."""
    only = config.model_copy(update={"searches": fresh_searches(config)})
    return [
        (s, q.model_copy(update={"pages": 1, "recency_hours": FRESH_WINDOW_HOURS}))
        for s, q in build_queries(only)
    ]
