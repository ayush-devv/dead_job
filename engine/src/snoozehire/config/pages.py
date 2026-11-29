"""Suggest the result-page count per search from the caps (A2, ``sizing.md`` section 1).

``pages = ceil(daily_cap / (listings_per_page x new_rate x eligible_rate))``, spread over
the enabled searches. Setting more pages than this only spends LinkedIn activity on
jobs the daily cap will never let SnoozeHire apply to. A search's own ``pages`` value
always wins (A2: configurable and persistent).
"""

from __future__ import annotations

import math
from dataclasses import dataclass

from snoozehire.contracts.config import SearchConfig, SnoozeHireConfig

__all__ = [
    "ELIGIBLE_RATE",
    "LISTINGS_PER_PAGE",
    "MAX_PAGES",
    "NEW_RATE",
    "PageSuggestion",
    "pages_for",
    "suggest_pages",
]

LISTINGS_PER_PAGE = 25
"""``[A]`` listings per LinkedIn results page (verify per source)."""
NEW_RATE = 0.60
"""``[A]`` share of listings not seen before (X8 dedup)."""
ELIGIBLE_RATE = 0.38
"""``[E]`` share of new listings that pass screening (prototype skip rate)."""
MAX_PAGES = 40
"""Upper bound of ``SearchConfig.pages``."""


@dataclass(frozen=True, slots=True)
class PageSuggestion:
    """The suggested page budget and how it was derived."""

    total_pages: int
    per_search: int
    searches: int
    listings_needed: int

    def explain(self) -> str:
        """One line for the CLI and the setup wizard."""
        if self.total_pages == 0:
            return "the daily application cap is 0, so no result pages are needed"
        return (
            f"about {self.listings_needed} listings a day are needed to reach the daily cap: "
            f"{self.total_pages} result page(s) in total, {self.per_search} per search "
            f"over {self.searches} search(es)"
        )


def suggest_pages(
    config: SnoozeHireConfig,
    *,
    listings_per_page: int = LISTINGS_PER_PAGE,
    new_rate: float = NEW_RATE,
    eligible_rate: float = ELIGIBLE_RATE,
) -> PageSuggestion:
    """Suggest pages per search from ``caps.applications_per_day`` (A2)."""
    if listings_per_page < 1 or not 0 < new_rate <= 1 or not 0 < eligible_rate <= 1:
        msg = "listings_per_page must be >= 1 and the rates must be in (0, 1]"
        raise ValueError(msg)
    cap = config.caps.applications_per_day
    searches = max(1, sum(1 for s in config.searches if s.enabled))
    if cap == 0:
        return PageSuggestion(total_pages=0, per_search=0, searches=searches, listings_needed=0)
    listings = math.ceil(cap / (new_rate * eligible_rate))
    total = math.ceil(listings / listings_per_page)
    per_search = min(MAX_PAGES, max(1, math.ceil(total / searches)))
    return PageSuggestion(
        total_pages=total, per_search=per_search, searches=searches, listings_needed=listings
    )


def pages_for(config: SnoozeHireConfig, search: SearchConfig) -> int:
    """Pages to fetch for ``search``: its own setting, else the suggestion (A2)."""
    if search.pages is not None:
        return search.pages
    return suggest_pages(config).per_search
