"""End-to-end fixtures (BUILD_BRIEF section 5): the "Acme Careers" testbed portal, the
fake Gmail (IMAP + SMTP on loopback), the attacker's sink, a headless Chromium and a
fully wired engine (core store and policy on SQLite, resume parts, browser gate, tier-1
adapters, mail connector, spine workflow) driven by a scripted ``FakeDriver``.

Nothing here reaches the internet or a real model:

* the portal is served on 127.0.0.1 and addressed as ``acme-careers.localhost``, a
  loopback name the tier-1 ``testbed`` adapter recognises; Chromium's resolver maps it
  to 127.0.0.1 and refuses every other name except ``localhost``;
* the evil sink is addressed as ``localhost``, so it is a different host for pinning;
* the portal mails its verification code to the fake Gmail's SMTP, and the engine reads
  it back over the fake IMAP (BF4);
* every model step is a scripted :class:`FakeDriver` result.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Iterator, Sequence
from dataclasses import dataclass, field
from pathlib import Path

import pytest
from playwright.async_api import Error as PlaywrightError
from playwright.async_api import async_playwright
from testbed.catalog import JOB_FOR, Scenario
from testbed.evil import EvilSink
from testbed.server import EvilServer, TestbedServer
from testbed.settings import TestbedSettings

from snoozehire.app import Engine, EngineSettings, build_engine
from snoozehire.browser.settings import BrowserMode, BrowserSettings
from snoozehire.config import StaticConfigProvider
from snoozehire.contracts.adapters import (
    CONTRACT_VERSION,
    DiscoveryResult,
    DiscoveryStatus,
    SearchQuery,
    SourceContext,
)
from snoozehire.contracts.config import (
    LocationConfig,
    MailConfig,
    SearchConfig,
    SnoozeHireConfig,
)
from snoozehire.contracts.connectors import MailConnector
from snoozehire.contracts.driver import FakeDriver, StepKind, StepResult, Usage
from snoozehire.contracts.jobs import (
    JobPosting,
    LifecycleState,
    Opportunity,
    ScreeningDecision,
    SourceKind,
)
from snoozehire.contracts.resume import EvaluationReport, FactBank, Profile, RubricItem
from snoozehire.discovery.registry import SourceRegistry
from snoozehire.discovery.runner import DiscoveryReport, DiscoveryRunner
from snoozehire.mail.connector import ImapSmtpConnector
from snoozehire.mail.gates import PolicyOtpGate
from snoozehire.mail.otp import OtpReadSchedule
from snoozehire.mail.sent_log import InMemorySentLog
from snoozehire.screening import Screener
from snoozehire.spine.workflow import JobRunReport
from snoozehire.tailoring.jd import JdFields
from snoozehire.tailoring.tailor import TailorOutput
from tests.mail.fakes import FakeGmail, fake_settings
from tests.resume.conftest import rich_bank, truthful_resume

__all__ = [
    "MEMBER",
    "TESTBED_HOST",
    "World",
    "asha_config",
    "no_sleep",
    "queue_round",
    "script_prepare",
]

MEMBER = "asha"
TESTBED_HOST = "acme-careers.localhost"
CHROMIUM_ARGS = [
    f"--host-resolver-rules=MAP {TESTBED_HOST} 127.0.0.1 , MAP * ~NOTFOUND , "
    "EXCLUDE localhost , EXCLUDE 127.0.0.1"
]


async def no_sleep(seconds: float) -> None:
    """Pacing and spacing return at once in tests (no real waits)."""
    del seconds


def browser_settings() -> BrowserSettings:
    """Headless, offline and fast; real hosts stay unreachable (``live`` off). No visible
    fallback window ever opens in a test run (``headed_fallback`` off)."""
    return BrowserSettings(
        mode=BrowserMode.EPHEMERAL,
        headless=True,
        headed_fallback=False,
        chromium_args=CHROMIUM_ARGS,
        settle_timeout_ms=400,
        post_act_grace_ms=250,
        confirmation_wait_ms=4_000,
        action_timeout_ms=4_000,
        navigation_timeout_ms=10_000,
        linkedin_min_interval_seconds=0.0,
    )


def asha_config(**update: object) -> SnoozeHireConfig:
    """Asha Test looks for backend roles in Indian cities; mail is set up (M1)."""
    base: dict[str, object] = {
        "member_id": MEMBER,
        "timezone": "Asia/Kolkata",
        "locations": LocationConfig(cities=["Pune", "Hyderabad", "Bengaluru"], countries=["IN"]),
        "mail": MailConfig(enabled=True, address="asha.test@example.com"),
        "searches": [
            SearchConfig(name="testbed", source=SourceKind.TESTBED, keywords=["Engineer"])
        ],
    }
    base.update(update)
    return SnoozeHireConfig.model_validate(base)


class TestbedCareersSource:
    """A discovery source reading the testbed's catalog (X1): what a company-careers or
    public ATS board source returns for the portal."""

    __test__ = False
    name = "testbed-careers"
    kind = SourceKind.TESTBED
    contract_version = CONTRACT_VERSION

    def __init__(self, postings: Sequence[JobPosting]) -> None:
        self.postings = list(postings)
        self.calls = 0

    async def discover(self, query: SearchQuery, ctx: SourceContext) -> DiscoveryResult:
        del query, ctx
        self.calls += 1
        return DiscoveryResult(
            source=self.name, status=DiscoveryStatus.OK, postings=list(self.postings)
        )


def evaluation(score: float = 96.0) -> EvaluationReport:
    """A recruiter-rubric grade with every default criterion (C4)."""
    maxima = {
        "must_have_coverage": 30.0,
        "relevance": 20.0,
        "impact": 20.0,
        "seniority_fit": 15.0,
        "clarity": 15.0,
    }
    ratio = score / 100.0
    return EvaluationReport(
        score=score,
        rubric=[
            RubricItem(name=name, score=top * ratio, max_score=top, comment="ok")
            for name, top in maxima.items()
        ],
        summary="Strong backend match.",
        concerns=[],
    )


def script_prepare(driver: FakeDriver, *, score: float = 96.0) -> None:
    """Script one JD extraction and one ATS-loop round (tailor + evaluator) for a job
    tailored from :func:`~tests.resume.conftest.rich_bank` (C5-C7)."""
    driver.queue(
        StepResult.ok(
            JdFields(
                required_skills=["Python", "FastAPI", "PostgreSQL"],
                years_min=2,
                keywords=["backend", "APIs"],
            ),
            usage=Usage(turns=1, input_tokens=900, output_tokens=200),
        ),
        kind=StepKind.JD_EXTRACT,
    )
    queue_round(driver, score=score)


def queue_round(driver: FakeDriver, *, score: float = 96.0) -> None:
    """Script one more ATS-loop round."""
    driver.queue(
        StepResult.ok(
            TailorOutput(sections=truthful_resume().sections),
            usage=Usage(turns=1, input_tokens=2_000, output_tokens=900),
        ),
        kind=StepKind.TAILOR,
    )
    driver.queue(
        StepResult.ok(
            evaluation(score), usage=Usage(turns=1, input_tokens=1_500, output_tokens=300)
        ),
        kind=StepKind.EVALUATE,
    )


@dataclass
class World:
    """One fully wired engine plus the portal, the mailbox and the attacker's sink."""

    engine: Engine
    testbed: TestbedServer
    gmail: FakeGmail
    evil: EvilServer
    driver: FakeDriver
    configs: StaticConfigProvider
    profile: Profile
    fact_bank: FactBank
    connector: ImapSmtpConnector
    reports: list[DiscoveryReport] = field(default_factory=list[DiscoveryReport])

    # ------------------------------------------------------------------ setup

    def configure(self, **update: object) -> SnoozeHireConfig:
        """Replace Asha's config (the policy and the spine read it on every call)."""
        config = asha_config(**update)
        self.configs.set(config)
        return config

    def posting(self, scenario: Scenario) -> JobPosting:
        """The contract posting of the scenario's job, served by this testbed."""
        return self.testbed.job_posting(JOB_FOR[scenario])

    async def discover(self, *scenarios: Scenario) -> DiscoveryReport:
        """Discover the scenarios' postings and screen them with the real screener (A4)."""
        registry = SourceRegistry()
        registry.register(TestbedCareersSource([self.posting(s) for s in scenarios]))
        config = self.configs.get(MEMBER)
        runner = DiscoveryRunner(
            registry=registry,
            store=self.engine.store,
            policy=self.engine.policy,
            screener=Screener(config, profile=self.profile, fact_bank=self.fact_bank),
        )
        report = await runner.run(config)
        self.reports.append(report)
        return report

    async def eligible(self, scenario: Scenario) -> Opportunity:
        """Store the posting and mark it eligible, skipping the screening rules (for the
        trap scenarios, whose stacks need not match Asha's)."""
        created = await self.engine.store.upsert_posting(MEMBER, self.posting(scenario))
        decision = ScreeningDecision(eligible=True, outcome=LifecycleState.SCREENED_ELIGIBLE)
        return await self.engine.store.record_screening(MEMBER, created.opportunity.id, decision)

    async def opportunity(self, scenario: Scenario) -> Opportunity:
        """The stored opportunity of the scenario's job."""
        identity = self.posting(scenario).identity()
        opp = await self.engine.store.find_by_identity(MEMBER, identity)
        assert opp is not None, f"no opportunity for {scenario.value}"
        return opp

    def script_prepare(self, *, score: float = 96.0) -> None:
        """Script one JD extraction and one tailoring round (tailor + evaluator)."""
        script_prepare(self.driver, score=score)

    def queue_round(self, *, score: float = 96.0) -> None:
        """Script one more ATS-loop round."""
        queue_round(self.driver, score=score)

    async def run(self, opportunity_id: str) -> JobRunReport:
        """Run the job workflow for one opportunity."""
        return await self.engine.run_job(MEMBER, opportunity_id)

    # ------------------------------------------------------------------ ground truth

    def accepted(self) -> int:
        """Applications the portal accepted (the R1 ground truth)."""
        return len(self.testbed.state.accepted_submissions())

    def attempts(self) -> int:
        """Every submission attempt the portal saw, accepted or not."""
        return len(self.testbed.state.submissions())

    def evidence_files(self, opportunity_id: str) -> list[Path]:
        """Evidence files the engine saved for one opportunity (BF3)."""
        folder = self.engine.settings.data_dir / "evidence" / MEMBER / opportunity_id
        return sorted(p for p in folder.rglob("*") if p.is_file()) if folder.exists() else []


@pytest.fixture
def gmail() -> Iterator[FakeGmail]:
    """Asha's fake Gmail account."""
    with FakeGmail() as account:
        yield account


@pytest.fixture
def evil() -> Iterator[EvilServer]:
    """The attacker's sink of the injection scenario (S3)."""
    with EvilServer(EvilSink()) as server:
        yield server


@pytest.fixture
def testbed(gmail: FakeGmail, evil: EvilServer) -> Iterator[TestbedServer]:
    """The Acme Careers portal, mailing its codes to the fake Gmail."""
    settings = TestbedSettings(
        smtp_host=gmail.smtp.host,
        smtp_port=gmail.smtp.port,
        evil_base_url=evil.base_url,
        seed=7,
    )
    with TestbedServer(settings, url_host=TESTBED_HOST) as server:
        yield server


@pytest.fixture
async def _chromium() -> None:
    """Skip when Chromium is not installed (CI installs it)."""
    async with async_playwright() as pw:
        try:
            browser = await pw.chromium.launch(headless=True)
        except PlaywrightError as exc:
            pytest.skip(f"Chromium is not available: {exc.message.splitlines()[0]}")
        await browser.close()


@pytest.fixture
async def world(
    tmp_path: Path,
    testbed: TestbedServer,
    gmail: FakeGmail,
    evil: EvilServer,
    asha_profile: Profile,
    _chromium: None,
) -> AsyncIterator[World]:
    """A fully wired engine for Asha Test, with a migrated SQLite database."""
    configs = StaticConfigProvider([asha_config()])
    driver = FakeDriver()
    holder: dict[str, MailConnector] = {}
    engine = build_engine(
        EngineSettings(
            data_dir=tmp_path / "data",
            browser=browser_settings(),
            # Discovery, the collector and the inbox read the testbed's LinkedIn-like site.
            linkedin_base_url=testbed.url("/linkedin"),
        ),
        configs=configs,
        driver=driver,
        secrets=gmail.secrets(MEMBER),
        mail=lambda member_id: holder.get(member_id),
        sleeper=no_sleep,
    )
    connector = ImapSmtpConnector(
        MEMBER,
        fake_settings(gmail),
        gmail.secrets(MEMBER),
        PolicyOtpGate(engine.policy),
        sent_log=InMemorySentLog(),
        member_dir=tmp_path / "data" / "members" / MEMBER,
        read_schedule=OtpReadSchedule((0.5, 2.0)),
    )
    holder[MEMBER] = connector
    await engine.prepare(migrate=True)
    fact_bank = await engine.fact_banks.save(rich_bank(MEMBER))
    profile = await engine.profiles.save(asha_profile)
    built = World(
        engine=engine,
        testbed=testbed,
        gmail=gmail,
        evil=evil,
        driver=driver,
        configs=configs,
        profile=profile,
        fact_bank=fact_bank,
        connector=connector,
    )
    try:
        yield built
    finally:
        await engine.close()
