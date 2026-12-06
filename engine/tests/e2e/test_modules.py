"""Every scheduled module runs in production (H1; A1, A2, X1, D1-D5, E2-E5, E4, BF16).

The runtime ``console serve`` builds registers one runner per schedule, and each tick
goes through the spine's ticker (kill switch, pause, run window) exactly as the DBOS
schedules call it:

* **discovery** reads the testbed's LinkedIn-like search in the member's own browser
  (Chromium), opens the job page, stores and screens the job;
* the **collector** reads the testbed's post search, classifies (scripted FakeDriver),
  routes every post and keeps a durable post log, so a second scan never re-classifies;
* the **mail monitor** reads an interview invitation from the fake Gmail: the
  opportunity moves to ``interview``, an action item with its deadline is stored and
  the member is alerted; a long-silent application turns ``ghosted``;
* the **LinkedIn inbox** reads the messaging fixtures: recruiter DMs become inbox
  events, move the lifecycle and alert; an unchanged thread is not reopened after a
  restart.

Nothing reaches the internet or a real model.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path
from typing import cast

import pytest
from pydantic import SecretStr

from snoozehire.app import Engine, EngineRuntime, EngineSettings, build_engine
from snoozehire.app.console import build_console
from snoozehire.collector.classifier import PostClassification
from snoozehire.collector.linkedin import FixturePageSource, PageSnapshot, PageSource
from snoozehire.collector.rules import CallToAction
from snoozehire.collector.sql_store import SqlPostStore
from snoozehire.collector.store import PostRoute
from snoozehire.config import StaticConfigProvider
from snoozehire.config.paths import DATABASE_FILE
from snoozehire.console.settings import ConsoleSettings
from snoozehire.contracts._base import MemberId, utc_now
from snoozehire.contracts.config import RunMode, SearchConfig
from snoozehire.contracts.connectors import (
    ActionItemKind,
    InboxChannel,
    MailConnector,
    MessageClass,
    NotificationKind,
)
from snoozehire.contracts.driver import FakeDriver, StepKind, StepResult, StepSpec
from snoozehire.contracts.jobs import (
    ApplyRoute,
    ApplyRouteKind,
    JobPosting,
    LifecycleState,
    Opportunity,
    ParkReason,
    SourceKind,
    SourceRef,
)
from snoozehire.contracts.policy import BudgetKind
from snoozehire.inbox.sql_store import SqlInboxStore
from snoozehire.mail.connector import ImapSmtpConnector
from snoozehire.mail.gates import PolicyOtpGate
from snoozehire.mail.sent_log import InMemorySentLog
from snoozehire.spine.runtime import ScheduledModule
from snoozehire.store.db import Database
from snoozehire.store.migrations import upgrade
from snoozehire.store.repositories import InboxRepository
from tests.e2e.conftest import MEMBER, World, asha_config, no_sleep
from tests.mail.fakes import FakeGmail, MemorySecretStore, fake_settings, make_email
from tests.outreach.helpers import FakeClock, RecordingNotifier, fixture_text

pytestmark = pytest.mark.e2e

SECRET = "s" * 40
TOKEN = "t" * 32


async def _members() -> list[MemberId]:
    return [MEMBER]


# --------------------------------------------------------------------------- wiring


async def test_the_console_runtime_has_a_runner_for_every_schedule(tmp_path: Path) -> None:
    """H1: ``console serve``'s runtime never reports a tick as "no runner registered"."""
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    db = Database.for_sqlite_file(data_dir / DATABASE_FILE)
    await upgrade(db)
    await db.dispose()
    settings = ConsoleSettings(
        mode=RunMode.LAPTOP,
        data_dir=data_dir,
        session_secret=SecretStr(SECRET),
        laptop_token=SecretStr(TOKEN),
        laptop_member_id=MEMBER,
    )
    console = build_console(settings, secrets=MemorySecretStore())
    try:
        assert console.runtime.spine.ticker.modules() == frozenset(ScheduledModule)
    finally:
        await console.engine.close()


# --------------------------------------------------------------------------- discovery


async def test_scheduled_discovery_finds_and_screens_linkedin_jobs(world: World) -> None:
    world.configure(
        searches=[
            SearchConfig(
                name="linkedin backend",
                source=SourceKind.LINKEDIN_SEARCH,
                keywords=["Backend"],
                locations=["Pune"],
                pages=1,
            )
        ]
    )
    runtime = EngineRuntime(world.engine, members=_members)

    tick = await runtime.spine.ticker.tick(MEMBER, ScheduledModule.DISCOVERY, utc_now())

    assert tick.status == "ran", tick.detail
    found = await world.engine.store.list_for_member(MEMBER)
    linkedin = [
        o
        for o in found
        if any(r.source is SourceKind.LINKEDIN_SEARCH for r in o.posting.source_refs)
    ]
    assert [o.posting.title for o in linkedin] == ["Backend Engineer II"]
    [job] = linkedin
    assert job.posting.description  # the job page was opened for the JD (A3)
    assert job.state is not LifecycleState.DISCOVERED  # screened (A4)
    hits = world.testbed.state.linkedin_hits()
    assert hits.get("/linkedin/jobs/search/") == 1
    assert hits.get("/linkedin/jobs/view/4100000001/") == 1
    # S1: every LinkedIn page went through the shared action budget.
    budgets = await world.engine.policy.budget_status(MEMBER)
    used = sum(b.used for b in budgets if b.kind is BudgetKind.LINKEDIN_ACTIONS_PER_DAY)
    assert used >= 2


# --------------------------------------------------------------------------- collector


@dataclass
class _Classifier:
    """Scripted ``classify_post`` outputs for the testbed's feed posts (no real model)."""

    calls: int = 0

    def __call__(self, spec: StepSpec) -> StepResult:
        self.calls += 1
        post = cast("dict[str, object]", spec.input["post"])
        text = str(post["text"])
        links = cast("list[str]", post["links"])
        if "Apply here" in text:
            return StepResult.ok(
                PostClassification(
                    is_hiring=True,
                    role_fit=True,
                    role_title="Backend Engineer II",
                    company="Acme Careers Testbed",
                    locations=["Pune"],
                    call_to_action=CallToAction.JOB_LINK,
                    apply_url=links[0] if links else None,
                    confidence=0.95,
                )
            )
        if "DM me" in text:
            return StepResult.ok(
                PostClassification(
                    is_hiring=True,
                    role_fit=True,
                    role_title="SDE 2",
                    company="Fictional Fintech",
                    locations=["Bengaluru"],
                    call_to_action=CallToAction.DM_ME,
                    confidence=0.9,
                )
            )
        if "registration fee" in text:
            return StepResult.ok(
                PostClassification(
                    is_hiring=True,
                    role_fit=True,
                    company="Quick Jobs Placement",
                    call_to_action=CallToAction.NONE,
                    confidence=0.6,
                )
            )
        return StepResult.ok(
            PostClassification(is_hiring=False, role_fit=False, confidence=0.8, reason="other")
        )


async def test_scheduled_collector_routes_posts_and_keeps_a_durable_log(world: World) -> None:
    world.configure(
        searches=[
            SearchConfig(name="posts", source=SourceKind.LINKEDIN_POST, keywords=["backend"]),
        ],
        caps={"post_scans_per_day": 2},
    )
    classifier = _Classifier()
    world.driver.queue(*([classifier] * 20), kind=StepKind.CLASSIFY_POST)
    runtime = EngineRuntime(world.engine, members=_members)

    tick = await runtime.spine.ticker.tick(MEMBER, ScheduledModule.COLLECTOR, utc_now())

    assert tick.status == "ran", tick.detail
    assert world.testbed.state.linkedin_hits().get("/linkedin/search/results/content/") == 1
    # D4: every post is logged with its decision, in the durable store.
    log = await SqlPostStore(world.engine.db).list_for_member(MEMBER)
    assert len(log) == 8
    routes = {r.post.post_id: r.decision for r in log}
    apply_post = routes["7400000000000000001"]
    assert apply_post.route is PostRoute.APPLY
    assert apply_post.opportunity_id is not None
    applied = await world.engine.store.get(MEMBER, apply_post.opportunity_id)
    assert applied is not None
    assert applied.state is not LifecycleState.DISCOVERED  # screened like discovery (A4)
    dm_post = routes["7400000000000000004"]
    assert dm_post.route is PostRoute.PARK_DM
    assert dm_post.opportunity_id is not None
    parked = await world.engine.store.get(MEMBER, dm_post.opportunity_id)
    assert parked is not None
    assert parked.parked is not None
    assert parked.parked.reason is ParkReason.DM_OR_COMMENT
    assert routes["7400000000000000006"].route is PostRoute.SKIP_SCAM  # D5
    assert classifier.calls == 8

    # A second scan (a restart's worth of state: the log is in SQL) re-classifies nothing.
    again = await world.engine.modules.run_collector(MEMBER)
    assert again is not None
    assert again.posts_repeat == 8
    assert again.posts_new == 0
    assert classifier.calls == 8


# --------------------------------------------------------------------------- mail + inbox


@dataclass
class _Mailbox:
    engine: Engine
    runtime: EngineRuntime
    gmail: FakeGmail
    clock: FakeClock
    notifier: RecordingNotifier
    data_dir: Path


def _engine(
    data_dir: Path,
    gmail: FakeGmail,
    clock: FakeClock,
    notifier: RecordingNotifier,
    pages: dict[str, str],
) -> Engine:
    configs = StaticConfigProvider([asha_config(timezone="Asia/Kolkata")])
    holder: dict[str, MailConnector] = {}

    def linkedin(member_id: MemberId) -> PageSource:
        del member_id
        return FixturePageSource(pages)

    engine = build_engine(
        EngineSettings(data_dir=data_dir),
        configs=configs,
        driver=FakeDriver(),
        secrets=gmail.secrets(MEMBER),
        mail=lambda member_id: holder.get(member_id),
        notifier=notifier,
        clock=clock,
        sleeper=no_sleep,
        linkedin_pages=linkedin,
    )
    holder[MEMBER] = ImapSmtpConnector(
        MEMBER,
        fake_settings(gmail),
        gmail.secrets(MEMBER),
        PolicyOtpGate(engine.policy),
        sent_log=InMemorySentLog(),
        member_dir=data_dir / "members" / MEMBER,
        clock=clock,
    )
    return engine


_RECRUITER = "https://www.linkedin.com/messaging/thread/2-R2xvYmV4LXJlY3J1aXRlcg==/"
_ASSESSMENT = "https://www.linkedin.com/messaging/thread/2-SW5pdGVjaC1hc3Nlc3NtZW50/"
_FRIEND = "https://www.linkedin.com/messaging/thread/2-QXNoYS1yZXBsaWVk/"
_PAGES = {
    "/messaging/": fixture_text("messaging_list.html"),
    _RECRUITER: fixture_text("messaging_thread_recruiter.html"),
    _ASSESSMENT: fixture_text("messaging_thread_assessment.html"),
    _FRIEND: fixture_text("messaging_thread_friend.html"),
}


@pytest.fixture
async def mailbox(tmp_path: Path, gmail: FakeGmail) -> AsyncIterator[_Mailbox]:
    clock = FakeClock(utc_now())
    notifier = RecordingNotifier()
    data_dir = tmp_path / "data"
    engine = _engine(data_dir, gmail, clock, notifier, _PAGES)
    await engine.prepare(migrate=True)
    runtime = EngineRuntime(engine, members=_members)
    box = _Mailbox(engine, runtime, gmail, clock, notifier, data_dir)
    try:
        yield box
    finally:
        await box.engine.close()


async def _submitted(engine: Engine, company: str, job_id: str) -> Opportunity:
    created = await engine.store.upsert_posting(
        MEMBER,
        JobPosting(
            title="Backend Engineer",
            company=company,
            apply_route=ApplyRoute(
                kind=ApplyRouteKind.EXTERNAL_PORTAL,
                url="https://boards.greenhouse.io/example/jobs/1",
            ),
            source_refs=[SourceRef(source=SourceKind.ATS_BOARD_API, source_job_id=job_id)],
        ),
    )
    for state in (
        LifecycleState.SCREENED_ELIGIBLE,
        LifecycleState.PREPARED,
        LifecycleState.SUBMITTED,
    ):
        await engine.store.transition(
            MEMBER, created.opportunity.id, state, reason="test", actor="engine"
        )
    opp = await engine.store.get(MEMBER, created.opportunity.id)
    assert opp is not None
    return opp


async def test_scheduled_mail_monitor_moves_the_lifecycle_and_stores_action_items(
    mailbox: _Mailbox,
) -> None:
    globex = await _submitted(mailbox.engine, "Globex Labs", "g-1")
    # A week ahead of the clock: a fixed date stops being a deadline once it has passed.
    by = mailbox.clock() + timedelta(days=7)
    mailbox.gmail.deliver(
        make_email(
            sender="no-reply@greenhouse-mail.io",
            subject="Globex Labs: interview invitation",
            text=(
                "We would like to invite you to an interview for the Backend Engineer role "
                f"at Globex Labs. Please pick a slot by {by.day} {by:%B %Y}: "
                "https://calendly.com/globex-labs/interview"
            ),
        ),
        received_at=mailbox.clock() - timedelta(minutes=5),
    )

    tick = await mailbox.runtime.spine.ticker.tick(
        MEMBER, ScheduledModule.MAIL_MONITOR, mailbox.clock()
    )

    assert tick.status == "ran", tick.detail
    moved = await mailbox.engine.store.get(MEMBER, globex.id)
    assert moved is not None
    assert moved.state is LifecycleState.INTERVIEW  # E2, E3
    [event] = await InboxRepository(mailbox.engine.db, MEMBER).list()
    assert event.channel is InboxChannel.EMAIL
    assert event.classification is MessageClass.INTERVIEW
    items = await InboxRepository(mailbox.engine.db, MEMBER).open_action_items()
    assert [item.kind for _, item in items] == [ActionItemKind.SCHEDULE_INTERVIEW]  # E5
    assert items[0][1].opportunity_id == globex.id
    assert items[0][1].deadline is not None
    assert [n.kind for n in mailbox.notifier.sent] == [NotificationKind.INTERVIEW]  # E6

    # The same mail on the next tick is a duplicate: no second event or alert.
    await mailbox.runtime.spine.ticker.tick(MEMBER, ScheduledModule.MAIL_MONITOR, mailbox.clock())
    assert len(await InboxRepository(mailbox.engine.db, MEMBER).list()) == 1
    assert len(mailbox.notifier.sent) == 1


async def test_scheduled_mail_monitor_ghosts_silent_applications(mailbox: _Mailbox) -> None:
    quiet = await _submitted(mailbox.engine, "Initech", "i-1")
    mailbox.clock.advance(days=22)

    await mailbox.runtime.spine.ticker.tick(MEMBER, ScheduledModule.MAIL_MONITOR, mailbox.clock())

    ghosted = await mailbox.engine.store.get(MEMBER, quiet.id)
    assert ghosted is not None
    assert ghosted.state is LifecycleState.GHOSTED  # E2: 21 days of silence


async def test_scheduled_linkedin_inbox_reads_dms_and_dedups_across_restarts(
    mailbox: _Mailbox,
) -> None:
    globex = await _submitted(mailbox.engine, "Globex Systems", "g-1")

    tick = await mailbox.runtime.spine.ticker.tick(
        MEMBER, ScheduledModule.LINKEDIN_INBOX, mailbox.clock()
    )

    assert tick.status == "ran", tick.detail
    events = await SqlInboxStore(mailbox.engine.db).events(MEMBER)
    assert {e.channel for e in events} == {InboxChannel.LINKEDIN_DM}
    by_thread = {e.thread_id: e for e in events}
    lena = by_thread["2-R2xvYmV4LXJlY3J1aXRlcg=="]
    assert lena.classification is MessageClass.INTERVIEW
    assert lena.opportunity_id == globex.id
    moved = await mailbox.engine.store.get(MEMBER, globex.id)
    assert moved is not None
    assert moved.state is LifecycleState.INTERVIEW
    assert NotificationKind.INTERVIEW in {n.kind for n in mailbox.notifier.sent}  # E6
    alerts = len(mailbox.notifier.sent)

    # A restart: a fresh engine on the same database does not reopen unchanged threads.
    await mailbox.engine.close()
    opened: list[str] = []

    class _Counting(FixturePageSource):
        async def fetch(self, url: str, *, scrolls: int = 0) -> PageSnapshot:
            opened.append(url)
            return await super().fetch(url, scrolls=scrolls)

    counting = _Counting(_PAGES)
    mailbox.engine = build_engine(
        EngineSettings(data_dir=mailbox.data_dir),
        configs=StaticConfigProvider([asha_config(timezone="Asia/Kolkata")]),
        driver=FakeDriver(),
        secrets=mailbox.gmail.secrets(MEMBER),
        notifier=mailbox.notifier,
        clock=mailbox.clock,
        sleeper=no_sleep,
        linkedin_pages=lambda member_id: counting,
    )
    report = await mailbox.engine.modules.run_inbox(MEMBER)
    assert report is not None
    assert report.threads_opened == 0
    assert report.unchanged == 3
    assert opened == ["https://www.linkedin.com/messaging/"]
    assert len(mailbox.notifier.sent) == alerts  # never re-alerted
