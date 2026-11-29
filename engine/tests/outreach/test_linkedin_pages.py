"""LinkedIn page access: shared action budget, pacing, host pinning and account-health
detection with auto-pause (S1, S7, H7, ADR-0005)."""

from __future__ import annotations

import random

import pytest

from snoozehire.collector.linkedin import (
    LINKEDIN_MODULES,
    ActionRefused,
    BudgetedLinkedIn,
    CdpPageSource,
    CdpSettings,
    FixturePageSource,
    HealthSignal,
    HttpPageSource,
    LinkedInSignedOut,
    Pacing,
    PageSnapshot,
    PageSource,
    detect_account_health,
)
from snoozehire.contracts.errors import AccountHealthWarning, ConfigError
from snoozehire.contracts.policy import BudgetKind, ModuleName, PauseReason
from tests.contracts.fakes import InMemoryPolicy
from tests.outreach.helpers import RecordingSleeper, fixture_text, serve_pages

FEED = "https://www.linkedin.com/feed/"


def reader(
    source: PageSource, policy: InMemoryPolicy, sleeper: RecordingSleeper | None = None
) -> BudgetedLinkedIn:
    pacing = Pacing(min_s=4, max_s=9, sleeper=sleeper or RecordingSleeper(), rng=random.Random(1))  # noqa: S311 - deterministic test jitter
    return BudgetedLinkedIn(
        source, policy=policy, member_id="asha", module=ModuleName.COLLECTOR, pacing=pacing
    )


@pytest.mark.parametrize(
    ("fixture", "url", "signal"),
    [
        ("linkedin_feed.html", FEED, HealthSignal.OK),
        ("linkedin_warning.html", FEED, HealthSignal.WARNING),
        ("linkedin_checkpoint.html", FEED, HealthSignal.VERIFICATION),
        (
            "linkedin_feed.html",
            "https://www.linkedin.com/checkpoint/challenge/abc",
            HealthSignal.VERIFICATION,
        ),
        ("linkedin_login.html", FEED, HealthSignal.SIGNED_OUT),
        ("linkedin_feed.html", "https://www.linkedin.com/authwall?trk=x", HealthSignal.SIGNED_OUT),
    ],
)
def test_account_health_detection(fixture: str, url: str, signal: HealthSignal) -> None:
    assert detect_account_health(PageSnapshot(url=url, html=fixture_text(fixture))) is signal


def test_restriction_page_is_detected() -> None:
    html = "<html><body><h1>Your account has been temporarily restricted</h1></body></html>"
    assert detect_account_health(PageSnapshot(url=FEED, html=html)) is HealthSignal.RESTRICTED


async def test_every_read_charges_the_shared_linkedin_budget() -> None:
    policy = InMemoryPolicy()
    source = FixturePageSource({"/feed/": fixture_text("linkedin_feed.html")})
    sleeper = RecordingSleeper()
    linkedin = reader(source, policy, sleeper)

    await linkedin.fetch(FEED, scrolls=3)
    await linkedin.fetch(FEED)

    assert policy.used[("asha", BudgetKind.LINKEDIN_ACTIONS_PER_DAY, None)] == 5
    assert linkedin.actions_used == 5
    assert linkedin.pages_read == 2
    assert source.requests == [(FEED, 3), (FEED, 0)]
    assert len(sleeper.waits) == 1  # pacing between actions, not before the first
    assert 4 <= sleeper.waits[0] <= 9


async def test_budget_exhaustion_stops_before_reading() -> None:
    policy = InMemoryPolicy(limits={BudgetKind.LINKEDIN_ACTIONS_PER_DAY: 3})
    source = FixturePageSource({"/feed/": fixture_text("linkedin_feed.html")})
    linkedin = reader(source, policy)
    await linkedin.fetch(FEED, scrolls=2)
    with pytest.raises(ActionRefused):
        await linkedin.fetch(FEED)
    assert len(source.requests) == 1


async def test_kill_switch_stops_linkedin_reads() -> None:
    policy = InMemoryPolicy()
    await policy.kill_switch.engage(member_id="asha", reason="stop", actor="member:asha")
    source = FixturePageSource({"/feed/": fixture_text("linkedin_feed.html")})
    with pytest.raises(ActionRefused, match="kill_switch"):
        await reader(source, policy).fetch(FEED)
    assert source.requests == []


async def test_warning_page_pauses_every_linkedin_module() -> None:
    policy = InMemoryPolicy()
    source = FixturePageSource({"/feed/": fixture_text("linkedin_warning.html")})
    with pytest.raises(AccountHealthWarning):
        await reader(source, policy).fetch(FEED)
    for module in LINKEDIN_MODULES:
        assert await policy.paused_reason("asha", module) is PauseReason.LINKEDIN_WARNING
    assert await policy.paused_reason("asha", ModuleName.OUTREACH) is None
    # Paused: the next read is refused by the policy layer before touching LinkedIn.
    with pytest.raises(ActionRefused):
        await reader(source, policy).fetch(FEED)


async def test_signed_out_session_raises_without_pausing() -> None:
    policy = InMemoryPolicy()
    source = FixturePageSource({"/feed/": fixture_text("linkedin_login.html")})
    with pytest.raises(LinkedInSignedOut):
        await reader(source, policy).fetch(FEED)
    assert await policy.paused_reason("asha", ModuleName.COLLECTOR) is None


async def test_reads_are_pinned_to_linkedin() -> None:
    policy = InMemoryPolicy()
    source = FixturePageSource({}, default="<html></html>")
    with pytest.raises(ValueError, match="not pinned"):
        await reader(source, policy).fetch("https://attacker.example/feed/")
    assert source.requests == []
    assert ("asha", BudgetKind.LINKEDIN_ACTIONS_PER_DAY, None) not in policy.used


async def test_http_source_reads_testbed_pages_over_localhost() -> None:
    policy = InMemoryPolicy()
    with serve_pages({"/feed/": fixture_text("linkedin_feed.html")}) as base:
        source = HttpPageSource()
        try:
            linkedin = BudgetedLinkedIn(
                source,
                policy=policy,
                member_id="asha",
                module=ModuleName.INBOX,
                pacing=Pacing(min_s=0, max_s=0),
                allowed_hosts=["127.0.0.1"],
            )
            snapshot = await linkedin.fetch(f"{base}/feed/")
        finally:
            await source.aclose()
    assert "Wonka Tech" in snapshot.html
    assert snapshot.status == 200


def test_live_cdp_reader_is_gated() -> None:
    with pytest.raises(ConfigError):
        CdpPageSource(CdpSettings(cdp_url="http://127.0.0.1:9222"))
    assert isinstance(
        CdpPageSource(CdpSettings(cdp_url="http://127.0.0.1:9222", enabled=True)), PageSource
    )
