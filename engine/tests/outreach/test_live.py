"""Live-only checks (``pytest -m live``), skipped by default and without configuration.

They touch real systems, so each needs explicit environment variables:

* ``SNOOZEHIRE_LIVE_REACHER_URL`` (+ optional ``SNOOZEHIRE_LIVE_REACHER_EMAIL``): a
  self-hosted Reacher with outbound port 25 (BF24).
* ``SNOOZEHIRE_LIVE_DNS=1``: real MX lookups with dnspython.
* ``SNOOZEHIRE_LIVE_CDP_URL``: the member's signed-in Chromium (ADR-0005); reads one
  LinkedIn feed page and the messaging page, within a 3-action budget.

Never point these at accounts that are not yours.
"""

from __future__ import annotations

import os

import pytest

from snoozehire.collector.linkedin import BudgetedLinkedIn, CdpPageSource, CdpSettings, Pacing
from snoozehire.collector.posts import parse_posts
from snoozehire.contracts._base import utc_now
from snoozehire.contracts.policy import BudgetKind, ModuleName
from snoozehire.inbox.parser import parse_conversation_list
from snoozehire.outreach.models import VerificationStatus
from snoozehire.outreach.reacher import DnsMxChecker, ReacherClient
from tests.contracts.fakes import InMemoryPolicy

pytestmark = pytest.mark.live


def _env(name: str) -> str:
    value = os.environ.get(name, "").strip()
    if not value:
        pytest.skip(f"{name} is not set")
    return value


async def test_live_reacher_answers() -> None:
    url = _env("SNOOZEHIRE_LIVE_REACHER_URL")
    email = os.environ.get("SNOOZEHIRE_LIVE_REACHER_EMAIL", "postmaster@example.com")
    async with ReacherClient(url) as client:
        verification = await client.check(email)
    assert verification.status in set(VerificationStatus)


async def test_live_mx_lookup() -> None:
    _env("SNOOZEHIRE_LIVE_DNS")
    checker = DnsMxChecker()
    assert await checker.has_mx("gmail.com") is True


async def test_live_linkedin_read_within_budget() -> None:
    cdp_url = _env("SNOOZEHIRE_LIVE_CDP_URL")
    policy = InMemoryPolicy(limits={BudgetKind.LINKEDIN_ACTIONS_PER_DAY: 3})
    reader = BudgetedLinkedIn(
        CdpPageSource(CdpSettings(cdp_url=cdp_url, enabled=True)),
        policy=policy,
        member_id="live",
        module=ModuleName.COLLECTOR,
        pacing=Pacing(min_s=4, max_s=8),
    )
    feed = await reader.fetch("https://www.linkedin.com/feed/", scrolls=1)
    assert isinstance(parse_posts(feed.html, now=utc_now()), list)
    inbox = await reader.fetch("https://www.linkedin.com/messaging/")
    assert isinstance(parse_conversation_list(inbox.html), list)
