"""Build a member's source registry from their config (X1, BF16, BF21, BF22).

Sources that reach real sites are **gated by config**: a source is registered only when
the member has an enabled saved search of its kind and the dependency it needs (a
browser page fetcher, a mailbox, an HTTP client) is provided. Without such a search
nothing touches the network.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Sequence

import httpx

from snoozehire.contracts.config import SnoozeHireConfig
from snoozehire.contracts.connectors import MailConnector
from snoozehire.contracts.jobs import SourceKind
from snoozehire.screening.locations import LocationResolver

from .fetch import PageFetcher
from .pages import COUNTRIES_EXTRA, build_queries
from .registry import SourceRegistry
from .sources.ats_boards import AtsBoardSource
from .sources.job_alerts import JobAlertEmailSource
from .sources.jobspy_boards import JobSpyBoardSource, JobSpyScraper, default_sites, run_jobspy
from .sources.linkedin_search import LinkedInSearchSource
from .sources.naukri_search import NaukriSearchSource

__all__ = ["build_registry"]


def build_registry(
    config: SnoozeHireConfig,
    *,
    linkedin_fetcher: PageFetcher | None = None,
    mail: MailConnector | None = None,
    http_client: httpx.AsyncClient | None = None,
    jobspy_scraper: JobSpyScraper | None = None,
    jobspy_sites: list[str] | None = None,
    linkedin_base_url: str = "https://www.linkedin.com",
    linkedin_hosts: Sequence[str] = ("linkedin.com",),
    naukri_fetcher: PageFetcher | None = None,
    naukri_base_url: str = "https://www.naukri.com",
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
) -> SourceRegistry:
    """Register the sources the member's enabled searches need.

    The LinkedIn source is registered whenever a LinkedIn fetcher is given, because it
    also opens jobs found in job-alert emails (A3, BF21). JobSpy boards follow the
    member's target countries (ON4 country packs) unless ``jobspy_sites`` is given.
    ``linkedin_base_url`` and ``linkedin_hosts`` pin the LinkedIn source (the testbed's
    LinkedIn-like site in tests); ``sleep`` paces the sources between requests.
    """
    resolver = LocationResolver.from_config(config.locations)
    kinds = {search.source for search in config.searches if search.enabled}
    registry = SourceRegistry()
    if linkedin_fetcher is not None and kinds & {
        SourceKind.LINKEDIN_SEARCH,
        SourceKind.JOB_ALERT_EMAIL,
    }:
        registry.register(
            LinkedInSearchSource(
                linkedin_fetcher,
                base_url=linkedin_base_url,
                allowed_hosts=linkedin_hosts,
                resolver=resolver,
                sleep=sleep,
            )
        )
    if naukri_fetcher is not None and SourceKind.NAUKRI_SEARCH in kinds:
        # The member's own signed-in browser reads Naukri's result pages (S1).
        registry.register(
            NaukriSearchSource(
                naukri_fetcher, base_url=naukri_base_url, resolver=resolver, sleep=sleep
            )
        )
    if SourceKind.JOBSPY in kinds:
        countries = {
            code
            for _, query in build_queries(config)
            for code in query.extras.get(COUNTRIES_EXTRA, "").split(",")
            if code
        }
        chosen = sorted(
            {
                site.strip().lower()
                for search in config.searches
                if search.enabled and search.source is SourceKind.JOBSPY
                for site in search.sites
                if site.strip() and site.strip().lower() != "linkedin"  # never via JobSpy (S1)
            }
        )
        for site in jobspy_sites or chosen or default_sites(sorted(countries)):
            registry.register(
                JobSpyBoardSource(
                    site, scraper=jobspy_scraper or run_jobspy, resolver=resolver, sleep=sleep
                )
            )
    if SourceKind.JOB_ALERT_EMAIL in kinds and mail is not None:
        registry.register(JobAlertEmailSource(mail, resolver=resolver))
    if SourceKind.ATS_BOARD_API in kinds and http_client is not None:
        registry.register(AtsBoardSource(http_client, resolver=resolver, sleep=sleep))
    return registry
