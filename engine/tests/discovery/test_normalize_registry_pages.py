"""Normalisation helpers, the source registry (X1, X5) and query building (A1, A2, LOC6)."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta

import pytest

from snoozehire.contracts.adapters import (
    CONTRACT_VERSION,
    DiscoveryResult,
    DiscoveryStatus,
    SearchQuery,
    SourceContext,
)
from snoozehire.contracts.config import (
    CapsConfig,
    LocationConfig,
    SearchConfig,
    SnoozeHireConfig,
)
from snoozehire.contracts.jobs import JobPosting, PortalKind, SourceKind
from snoozehire.contracts.resume import Level
from snoozehire.discovery.normalize import (
    LINKEDIN_JOB_ID,
    canonical_url,
    detect_portal,
    html_to_text,
    parse_relative_age,
    platform_keys,
    platform_keys_for_url,
    to_aware_datetime,
    unwrap_redirect,
)
from snoozehire.discovery.pages import (
    COUNTRIES_EXTRA,
    FRESH_WINDOW_HOURS,
    build_fresh_queries,
    build_queries,
    build_query,
    fresh_searches,
    suggest_pages,
)
from snoozehire.discovery.registry import RegistryError, SourceRegistry, contract_compatible
from tests.discovery.helpers import NOW, make_posting

# --------------------------------------------------------------------------- normalize


@pytest.mark.parametrize(
    ("url", "portal"),
    [
        ("https://boards.greenhouse.io/acme/jobs/1234567", PortalKind.GREENHOUSE),
        ("https://jobs.lever.co/acme/0b1c2d3e-0000-4000-8000-000000000001", PortalKind.LEVER),
        ("https://jobs.ashbyhq.com/acme/0b1c2d3e-0000-4000-8000-000000000002", PortalKind.ASHBY),
        ("https://acme.wd5.myworkdayjobs.com/en-US/careers/job/Pune/SDE_R-1", PortalKind.WORKDAY),
        ("https://www.linkedin.com/jobs/view/4012345678/", PortalKind.LINKEDIN),
        ("https://www.naukri.com/job-listings-sde-acme-pune-123456789012", PortalKind.NAUKRI),
        ("https://careers.example.com/jobs/1", PortalKind.UNKNOWN),
        (None, PortalKind.UNKNOWN),
    ],
)
def test_detect_portal(url: str | None, portal: PortalKind) -> None:
    assert detect_portal(url) is portal


def test_unwrap_linkedin_external_apply() -> None:
    wrapped = (
        "https://www.linkedin.com/jobs/view/externalApply/4012345678?url="
        "https%3A%2F%2Fboards.greenhouse.io%2Facme%2Fjobs%2F7654321%3Fgh_src%3Dli&urlHash=x"
    )
    assert unwrap_redirect(wrapped) == "https://boards.greenhouse.io/acme/jobs/7654321?gh_src=li"
    plain = "https://boards.greenhouse.io/acme/jobs/1"
    assert unwrap_redirect(plain) == plain


def test_canonical_url_drops_tracking() -> None:
    url = "https://WWW.LinkedIn.com/jobs/view/123456789/?trackingId=abc&refId=x&utm_source=y#top"
    assert canonical_url(url) == "https://www.linkedin.com/jobs/view/123456789"


@pytest.mark.parametrize(
    ("url", "key"),
    [
        ("https://www.linkedin.com/jobs/view/4012345678/?refId=1", "linkedin:4012345678"),
        ("https://www.linkedin.com/comm/jobs/view/4012345678", "linkedin:4012345678"),
        (
            "https://www.linkedin.com/jobs/view/backend-engineer-at-acme-4012345678",
            "linkedin:4012345678",
        ),
        ("https://www.linkedin.com/jobs/search/?currentJobId=4012345678", "linkedin:4012345678"),
        ("https://boards.greenhouse.io/acme/jobs/7654321", "greenhouse:7654321"),
        ("https://careers.example.com/open?gh_jid=7654321", "greenhouse:7654321"),
        (
            "https://jobs.lever.co/acme/0B1C2D3E-0000-4000-8000-000000000001/apply",
            "lever:0b1c2d3e-0000-4000-8000-000000000001",
        ),
        ("https://in.indeed.com/viewjob?jk=abc123def456", "indeed:abc123def456"),
        ("https://www.naukri.com/job-listings-sde-acme-pune-123456789012", "naukri:123456789012"),
    ],
)
def test_platform_keys_for_url(url: str, key: str) -> None:
    assert key in platform_keys_for_url(url)


def test_platform_keys_of_posting() -> None:
    posting = make_posting(extras={LINKEDIN_JOB_ID: "4012345678"})
    assert "linkedin:4012345678" in platform_keys(posting)
    assert platform_keys(make_posting()) == frozenset()


def test_html_to_text_drops_scripts() -> None:
    html = "<div><p>Build APIs</p><script>alert('x')</script><ul><li>Python</li></ul>a<br>b</div>"
    text = html_to_text(html)
    assert "alert" not in text
    assert text.splitlines() == ["Build APIs", "Python", "a", "b"]
    assert html_to_text("plain text") == "plain text"
    assert html_to_text("  ") == ""


@pytest.mark.parametrize(
    ("text", "days"),
    [
        ("3 days ago", 3),
        ("2 weeks ago", 14),
        ("30+ days ago", 30),
        ("Reposted 1 month ago", 30),
        ("Just now", 0),
        ("yesterday", 1),
        ("5 hours ago", 5 / 24),
    ],
)
def test_parse_relative_age(text: str, days: float) -> None:
    parsed = parse_relative_age(text, NOW)
    assert parsed is not None
    assert (NOW - parsed) == timedelta(days=days)


def test_parse_relative_age_unknown() -> None:
    assert parse_relative_age("soon", NOW) is None


def test_to_aware_datetime() -> None:
    assert to_aware_datetime(date(2026, 11, 1)) == datetime(2026, 11, 1, tzinfo=NOW.tzinfo)
    assert to_aware_datetime("2026-11-01T10:00:00Z") == datetime(2026, 11, 1, 10, tzinfo=NOW.tzinfo)
    assert to_aware_datetime(1_764_000_000_000) is not None
    assert to_aware_datetime("not a date") is None
    assert to_aware_datetime(None) is None


# --------------------------------------------------------------------------- registry


@dataclass
class StubSource:
    """A minimal SourceAdapter for registry tests."""

    name: str = "stub"
    kind: SourceKind = SourceKind.TESTBED
    contract_version: str = CONTRACT_VERSION

    async def discover(self, query: SearchQuery, ctx: SourceContext) -> DiscoveryResult:
        del query, ctx
        return DiscoveryResult(source=self.name, status=DiscoveryStatus.ZERO_RESULTS)


@dataclass
class StubEnricher(StubSource):
    """A stub that can enrich postings from the testbed."""

    async def enrich(self, posting: JobPosting, ctx: SourceContext) -> JobPosting:
        del ctx
        return posting

    def can_enrich(self, posting: JobPosting) -> bool:
        return posting.source_refs[0].source is SourceKind.TESTBED


def test_register_and_lookup() -> None:
    registry = SourceRegistry()
    stub = registry.register(StubSource())
    other = registry.register(StubSource(name="other", kind=SourceKind.JOBSPY))
    assert registry.get("stub") is stub
    assert registry.for_kind(SourceKind.JOBSPY) == [other]
    assert registry.names() == ["stub", "other"]
    assert len(registry) == 2
    assert "stub" in registry
    assert list(registry) == [stub, other]


def test_duplicate_name_is_refused() -> None:
    registry = SourceRegistry()
    registry.register(StubSource())
    with pytest.raises(RegistryError, match="already registered"):
        registry.register(StubSource())


def test_incompatible_contract_is_refused() -> None:
    with pytest.raises(RegistryError, match="contract"):
        SourceRegistry().register(StubSource(contract_version="2.0"))
    assert contract_compatible("1.7")
    assert not contract_compatible("0.9")


def test_non_adapter_and_unknown_name() -> None:
    registry = SourceRegistry()
    with pytest.raises(RegistryError):
        registry.register(object())  # type: ignore[arg-type]
    with pytest.raises(RegistryError, match="no source adapter"):
        registry.get("missing")
    with pytest.raises(RegistryError, match="non-empty"):
        registry.register(StubSource(name=""))


def test_enricher_lookup() -> None:
    registry = SourceRegistry()
    registry.register(StubSource())
    enricher = registry.register(StubEnricher(name="enricher"))
    assert registry.enricher_for(make_posting()) is enricher
    assert registry.enricher_for(make_posting(source=SourceKind.JOBSPY)) is None


# --------------------------------------------------------------------------- pages (A2)


def test_suggest_pages_matches_sizing_formula() -> None:
    caps = CapsConfig()
    assert suggest_pages(caps) == 5  # ceil(25 / (25 * 0.6 * 0.38))
    assert suggest_pages(caps, searches=2) == 3
    assert suggest_pages(caps, searches=10) == 1
    assert suggest_pages(caps.model_copy(update={"applications_per_day": 0})) == 1
    assert suggest_pages(caps.model_copy(update={"applications_per_day": 200})) == 36
    with pytest.raises(ValueError, match="positive"):
        suggest_pages(caps, new_rate=0)


def test_build_query_uses_config(asha_config: SnoozeHireConfig) -> None:
    search = SearchConfig(name="backend", keywords=["backend engineer"], levels=[Level.SDE_2])
    query = build_query(search, asha_config)
    assert query.pages == 5
    assert query.locations == ["Pune", "Hyderabad"]
    assert query.levels == [Level.SDE_2]
    assert query.extras[COUNTRIES_EXTRA] == "IN"
    assert query.recency_days == 7


def test_build_query_keeps_explicit_pages_and_locations(asha_config: SnoozeHireConfig) -> None:
    search = SearchConfig(name="b", keywords=["sde"], pages=2, locations=["Bengaluru"])
    query = build_query(search, asha_config)
    assert (query.pages, query.locations) == (2, ["Bengaluru"])


def test_build_query_country_names_when_no_cities() -> None:
    config = SnoozeHireConfig(locations=LocationConfig(countries=["IN", "GB"]))
    query = build_query(SearchConfig(name="x", keywords=["sde"]), config)
    assert query.locations == ["India", "United Kingdom"]
    assert query.extras[COUNTRIES_EXTRA] == "IN,GB"


def test_build_queries_skips_disabled(asha_config: SnoozeHireConfig) -> None:
    config = asha_config.model_copy(
        update={
            "searches": [
                SearchConfig(name="a", keywords=["sde"]),
                SearchConfig(name="b", keywords=["backend"], enabled=False),
                SearchConfig(name="c", source=SourceKind.ATS_BOARD_API, companies=["lever:acme"]),
            ]
        }
    )
    queries = build_queries(config)
    assert [s.name for s, _ in queries] == ["a", "c"]
    assert queries[0][1].pages == 3  # 5 pages over 2 enabled searches
    assert queries[1][1].companies == ["lever:acme"]


def test_fresh_queries_are_one_page_of_the_last_hours(asha_config: SnoozeHireConfig) -> None:
    """The frequent fresh-jobs run: only the sites' own newest-first searches and the
    alert emails, one page each, over the last few hours; board scrapers wait for night."""
    config = asha_config.model_copy(
        update={
            "searches": [
                SearchConfig(name="li", keywords=["sde"], pages=4),
                SearchConfig(name="alerts", source=SourceKind.JOB_ALERT_EMAIL),
                SearchConfig(name="boards", source=SourceKind.JOBSPY, keywords=["sde"]),
                SearchConfig(name="off", keywords=["sde"], enabled=False),
            ]
        }
    )
    queries = build_fresh_queries(config)
    assert [s.name for s, _ in queries] == ["li", "alerts"]
    assert all(q.pages == 1 for _, q in queries)
    assert all(q.recency_hours == FRESH_WINDOW_HOURS for _, q in queries)
    assert [s.name for s in fresh_searches(config)] == ["li", "alerts"]
