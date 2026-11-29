"""Live-only checks, skipped by default (``uv run pytest -m live``). They touch real sites
and must be run by hand with the synthetic or owner account (implementation plan, S4).

* ``SNOOZEHIRE_LIVE_POSTING_URL`` (+ optional ``SNOOZEHIRE_LIVE_PORTAL``): BF1 against a
  real posting.
* ``SNOOZEHIRE_LIVE_APPLY_URL``: open a real application page in a dry run and check the
  gate marks its Submit control (S4); nothing is ever submitted.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from snoozehire.browser.evidence import EvidenceStore
from snoozehire.browser.hosts import host_of
from snoozehire.browser.posting import PostingStatus, check_posting_open
from snoozehire.browser.runtime import BrowserRuntime
from snoozehire.browser.session import SessionDeps
from snoozehire.browser.settings import BrowserMode
from snoozehire.contracts.jobs import PortalKind
from snoozehire.contracts.tools import ObserveInput
from tests.browser.conftest import browser_settings
from tests.browser.helpers import MEMBER, ReadyGate, fixed_clock, make_job
from tests.contracts.fakes import InMemoryPolicy

pytestmark = pytest.mark.live


async def test_live_posting_check() -> None:
    url = os.environ.get("SNOOZEHIRE_LIVE_POSTING_URL")
    if not url:
        pytest.skip("SNOOZEHIRE_LIVE_POSTING_URL is not set")
    portal = PortalKind(os.environ.get("SNOOZEHIRE_LIVE_PORTAL", "unknown"))
    result = await check_posting_open(url, portal=portal, live=True)
    assert result.status is not PostingStatus.UNKNOWN, result


async def test_live_gate_marks_submit_in_dry_run(tmp_path: Path) -> None:
    url = os.environ.get("SNOOZEHIRE_LIVE_APPLY_URL")
    if not url:
        pytest.skip("SNOOZEHIRE_LIVE_APPLY_URL is not set")
    settings = browser_settings(mode=BrowserMode.EPHEMERAL, live=True, chromium_args=[])
    job = make_job(
        url, tmp_path, allowed_hosts=[host_of(url)], portal=PortalKind.UNKNOWN, dry_run=True
    )
    deps = SessionDeps(
        policy=InMemoryPolicy(),
        evidence=EvidenceStore(tmp_path / "ev", MEMBER, job.opportunity_id, clock=fixed_clock),
        ats_gate=ReadyGate(),
        settings=settings,
    )
    async with BrowserRuntime(settings, member_id=MEMBER, data_dir=tmp_path) as runtime:
        session = await runtime.open_session(job, deps)
        await session.goto(url)
        snapshot = await session.observe(ObserveInput())
        assert any(n.submit_like for n in snapshot.nodes), "no Submit control recognised"
        await session.close()
