"""Fixtures for browser tests: a loopback fixture server and a headless Chromium.

Chromium runs with ``--host-resolver-rules`` that make every name except ``localhost``
unresolvable, so a page can never reach the internet; ``127.0.0.1`` and ``localhost``
both reach the fixture server and act as two different "domains" for pinning tests.
Tests that need Chromium are skipped when it is not installed
(``uv run playwright install chromium``).
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest
from playwright.async_api import BrowserContext
from playwright.async_api import Error as PlaywrightError

from snoozehire.browser.evidence import EvidenceStore
from snoozehire.browser.linkedin import LinkedInMeter
from snoozehire.browser.runtime import BrowserRuntime
from snoozehire.browser.session import GatedSession, SessionDeps
from snoozehire.browser.settings import BrowserMode, BrowserSettings
from snoozehire.contracts.policy import BudgetKind
from tests.browser.helpers import (
    MEMBER,
    FakeMail,
    FakeSecrets,
    FixtureServer,
    ReadyGate,
    RecordingEvents,
    fixed_clock,
    make_job,
)
from tests.contracts.fakes import InMemoryPolicy

NAUKRI_HOST = "www.naukri.com"
"""Reaches the fixture server in tests (fictional pages): the gate's Naukri rules are
keyed to this host, so its tests need the name, never the real site."""

NAUKRI_APPLY_PATH = "/cloudgateway-workflow/workflow-services/apply-workflow/v1/apply"
"""The fictional Naukri job page's apply call (the fixture server answers it)."""

TEST_CHROMIUM_ARGS = [
    f"--host-resolver-rules=MAP {NAUKRI_HOST} 127.0.0.1 , MAP * ~NOTFOUND , "
    "EXCLUDE localhost , EXCLUDE 127.0.0.1",
    # The fixture server's throwaway certificate for NAUKRI_HOST (Chromium opens that
    # name over HTTPS only). Nothing but loopback is reachable here.
    "--ignore-certificate-errors",
]

DEFAULT_POST_ROUTES = {
    "/submit": "/pages/thanks.html",
    "/step2": "/pages/hidden_submit.html",
    "/verify": "/pages/form.html",
    "/signin": "/pages/form.html",
    "/steal": "/pages/evil.html",
    "/portals/greenhouse/applications": "/portals/greenhouse/confirmation.html",
    "/portals/lever/apply": "/portals/lever/thanks.html",
    "/tb/step1": "/portals/testbed/step2.html",
    "/tb/step2": "/portals/testbed/verify.html",
    "/tb/verify": "/portals/testbed/review.html",
    "/tb/submit": "/portals/testbed/thanks.html",
}

ASHA_ANSWERS = {
    "first_name": "Asha",
    "last_name": "Test",
    "full_name": "Asha Test",
    "email": "asha.test@example.com",
    "phone": "+1-555-0100",
    "phone_country_code": "India (+91)",
    "city": "Pune",
    "current_company": "Example Corp",
    "linkedin_url": "https://example.com/in/asha-test",
    "sponsorship": "No",
    "work_authorization": "Yes",
    "notice_period": "30 days",
    "years_experience": "4",
    "how_heard": "LinkedIn",
    "eeo_gender": "Decline To Self Identify",
}
"""Asha Test's standing answers keyed by canonical question key (BF10)."""


def browser_settings(**overrides: Any) -> BrowserSettings:
    """Fast, offline settings for tests."""
    base: dict[str, Any] = {
        "mode": BrowserMode.EPHEMERAL,
        "headless": True,
        "chromium_args": TEST_CHROMIUM_ARGS,
        "settle_timeout_ms": 400,
        "post_act_grace_ms": 250,
        "confirmation_wait_ms": 3_000,
        "action_timeout_ms": 3_000,
        "navigation_timeout_ms": 8_000,
        "linkedin_min_interval_seconds": 0.0,
    }
    base.update(overrides)
    return BrowserSettings(**base)


@pytest.fixture(scope="session")
def fixture_server() -> Iterator[FixtureServer]:
    """One loopback server for the whole session."""
    server = FixtureServer(secure_hosts=(NAUKRI_HOST,)).start()
    yield server
    server.stop()


@pytest.fixture
def site(fixture_server: FixtureServer) -> FixtureServer:
    """The fixture server with default routes and a clean hit log."""
    state = fixture_server.state
    with state.lock:
        state.hits.clear()
    state.post_routes.clear()
    state.post_routes.update(DEFAULT_POST_ROUTES)
    state.post_json.clear()
    state.post_json[NAUKRI_APPLY_PATH] = (200, '{"applyStatus": {"123456789": "success"}}')
    state.status.clear()
    state.status["/pages/botwall.html"] = 403
    state.redirects.clear()
    return fixture_server


@pytest.fixture
async def browser_context(tmp_path: Path) -> AsyncIterator[BrowserContext]:
    """A fresh headless Chromium context (skips when Chromium is missing)."""
    runtime = BrowserRuntime(browser_settings(), member_id=MEMBER, data_dir=tmp_path)
    try:
        context = await runtime.start()
    except PlaywrightError as exc:
        await runtime.stop()
        pytest.skip(f"Chromium is not available: {exc.message.splitlines()[0]}")
    yield context
    await runtime.stop()


@dataclass
class Harness:
    """Builds gated sessions on fixture pages with in-memory policy and fakes."""

    site: FixtureServer
    context: BrowserContext
    tmp: Path
    policy: InMemoryPolicy = field(default_factory=InMemoryPolicy)
    events: RecordingEvents = field(default_factory=RecordingEvents)
    mail: FakeMail = field(default_factory=FakeMail)
    secrets: FakeSecrets = field(default_factory=FakeSecrets)
    gate: ReadyGate = field(default_factory=ReadyGate)
    sessions: list[GatedSession] = field(default_factory=list[GatedSession])
    evidence_root: Path | None = None

    def deps(self, settings: BrowserSettings | None = None, **overrides: Any) -> SessionDeps:
        """Session dependencies backed by the harness fakes."""
        root = self.evidence_root or (self.tmp / "evidence")
        values: dict[str, Any] = {
            "policy": self.policy,
            "evidence": EvidenceStore(root, MEMBER, "opp-1", clock=fixed_clock),
            "ats_gate": self.gate,
            "settings": settings or browser_settings(),
            "events": self.events,
            "mail": self.mail,
            "secrets": self.secrets,
            "linkedin": LinkedInMeter(self.policy, MEMBER, min_interval_seconds=0.0),
            "clock": fixed_clock,
        }
        values.update(overrides)
        return SessionDeps(**values)

    async def open(
        self,
        path: str,
        *,
        host: str = "127.0.0.1",
        settings: BrowserSettings | None = None,
        goto: bool = True,
        deps: SessionDeps | None = None,
        **job_kw: Any,
    ) -> GatedSession:
        """Open a session pinned to ``host`` and navigate to ``path``."""
        url = self.site.url(path, host=host)
        job_kw.setdefault("allowed_hosts", [host])
        job = make_job(url, self.tmp, **job_kw)
        session = await GatedSession.open(self.context, job, deps or self.deps(settings))
        self.sessions.append(session)
        if goto:
            await session.goto(url)
        return session

    def limit(self, kind: BudgetKind, value: float) -> None:
        """Cap one budget of the in-memory policy."""
        self.policy.limits[kind] = value


@pytest.fixture
async def harness(
    site: FixtureServer, browser_context: BrowserContext, tmp_path: Path
) -> AsyncIterator[Harness]:
    """A :class:`Harness` on the fixture server."""
    built = Harness(site=site, context=browser_context, tmp=tmp_path)
    yield built
    for session in built.sessions:
        await session.close()
