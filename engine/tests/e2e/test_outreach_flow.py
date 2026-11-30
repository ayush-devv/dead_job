"""Outreach end to end on the wired engine (O1-O7, S6, BF23, BF24, R1, PR-4).

An "email me" opportunity goes through the runtime's own scheduled runs, exactly as the
DBOS schedules call them:

* the ``follow_ups`` tick finds the address in the post, verifies it with Reacher (a
  fake on 127.0.0.1), checks genuineness, tailors the resume through the job
  workflow's ATS loop (O3, C5-C10), drafts from facts (a scripted FakeDriver) and
  sends **exactly one** email, with the tailored PDF attached, over the fake Gmail's
  SMTP; a second tick sends nothing;
* a draft that uses an inflating word (BF8) is refused by the machine fabrication
  check (C3) and never sent;
* five days later the same tick sends the **one** follow-up, on the same thread;
* the ``mail_monitor`` tick reads the contact's opt-out reply from the fake IMAP inbox
  and suppresses the address for good;
* a **fresh engine on the same database** (a restart) refuses to email that address,
  in the outreach pipeline and in the policy layer itself, and still reports an
  interrupted send as uncertain rather than as a duplicate.

Nothing reaches the internet or a real model.
"""

from __future__ import annotations

import hashlib
from collections.abc import AsyncIterator, Iterator
from dataclasses import dataclass
from datetime import datetime
from email.message import EmailMessage
from pathlib import Path

import pytest

from snoozehire.app import Engine, EngineRuntime, EngineSettings, build_engine
from snoozehire.config import StaticConfigProvider
from snoozehire.contracts._base import MemberId, utc_now
from snoozehire.contracts.connectors import MailConnector, MessageClass
from snoozehire.contracts.driver import FakeDriver, StepKind, StepResult
from snoozehire.contracts.errors import PolicyRefused
from snoozehire.contracts.jobs import (
    ApplyRoute,
    ApplyRouteKind,
    JobPosting,
    LifecycleState,
    Location,
    Opportunity,
    ParkReason,
    ScreeningDecision,
    SourceKind,
    SourceRef,
)
from snoozehire.contracts.policy import (
    BudgetCharge,
    BudgetKind,
    IdempotencyKey,
    ModuleName,
    PolicyRefusal,
    SideEffectKind,
    SideEffectRequest,
)
from snoozehire.contracts.resume import Profile
from snoozehire.contracts.tools import SendStatus
from snoozehire.mail.connector import ImapSmtpConnector
from snoozehire.mail.gates import PolicyOtpGate
from snoozehire.mail.sent_log import InMemorySentLog
from snoozehire.outreach.drafting import DraftOutput, DraftParagraph
from snoozehire.outreach.models import MessageStatus, OutreachMessage, contact_id_for
from snoozehire.outreach.pipeline import PipelineStatus
from snoozehire.outreach.sender import SendRequest
from snoozehire.outreach.sql_store import SqlOutreachStore
from snoozehire.spine.runtime import ScheduledModule
from snoozehire.store.repositories import InboxRepository, SuppressionRepository
from tests.e2e.conftest import MEMBER, asha_config, script_prepare
from tests.mail.fakes import FakeGmail, fake_settings
from tests.outreach.helpers import FakeClock, FakeReacher, serve_reacher
from tests.resume.conftest import rich_bank

pytestmark = pytest.mark.e2e

POSTER = "priya.raman@acmerobotics.example"
COMPANY = "Acme Robotics"
DRAFT = DraftOutput(
    subject="Backend Engineer role at Acme Robotics",
    paragraphs=[
        DraftParagraph(
            text="At Example Corp I built a FastAPI service handling 2,000 requests per second.",
            fact_ids=["bullet-1"],
        ),
        DraftParagraph(
            text="I also cut PostgreSQL query latency by 40% with better indexes.",
            fact_ids=["bullet-2"],
        ),
    ],
)


async def _no_sleep(seconds: float) -> None:
    del seconds


def _posting(post_id: str, title: str = "Backend Engineer") -> JobPosting:
    """A hiring post whose author asks candidates to email them (D3, O1, O2)."""
    return JobPosting(
        title=title,
        company=COMPANY,
        locations=[Location(raw="Pune", city="Pune", country="IN")],
        description="We're hiring a backend engineer (Python). Email your resume to me.",
        apply_route=ApplyRoute(kind=ApplyRouteKind.EMAIL, url=f"mailto:{POSTER}"),
        source_refs=[
            SourceRef(
                source=SourceKind.LINKEDIN_POST,
                source_job_id=post_id,
                url=f"https://www.linkedin.com/feed/update/urn:li:activity:{post_id}/",
            )
        ],
        extras={
            "contact_email": POSTER,
            "company_domain": "acmerobotics.example",
            "poster_name": "Priya Raman",
            "poster_company": COMPANY,
        },
    )


@dataclass
class Outreach:
    """A wired engine with its runtime, the fake Gmail, Reacher and a settable clock."""

    engine: Engine
    runtime: EngineRuntime
    gmail: FakeGmail
    clock: FakeClock
    driver: FakeDriver
    reacher_url: str
    data_dir: Path

    async def tick(self, module: ScheduledModule) -> str:
        """One scheduled run, through the spine's ticker (kill switch, pause, window)."""
        report = await self.runtime.spine.ticker.tick(MEMBER, module, self.clock())
        return report.status

    async def email_me(self, post_id: str, title: str = "Backend Engineer") -> Opportunity:
        """Store a screened-eligible "email me" opportunity (A4 ran before outreach)."""
        created = await self.engine.store.upsert_posting(MEMBER, _posting(post_id, title))
        decision = ScreeningDecision(eligible=True, outcome=LifecycleState.SCREENED_ELIGIBLE)
        return await self.engine.store.record_screening(MEMBER, created.opportunity.id, decision)

    def to_poster(self) -> list[EmailMessage]:
        """Every email the fake SMTP server accepted for the poster."""
        return [m.parsed() for m in self.gmail.smtp.messages if POSTER in m.rcpt_to]

    def script(self, draft: DraftOutput = DRAFT) -> None:
        """Script one first email: JD extraction and one ATS-loop round for the tailored
        resume (O3), then the draft."""
        script_prepare(self.driver)
        self.driver.queue(StepResult.ok(draft), kind=StepKind.DRAFT_OUTREACH)


def _attachments(message: EmailMessage) -> list[tuple[str, str, bytes]]:
    """``(file name, content type, payload)`` of every attachment."""
    out: list[tuple[str, str, bytes]] = []
    for part in message.iter_attachments():
        payload = part.get_payload(decode=True)
        assert isinstance(payload, bytes)
        out.append((part.get_filename() or "", part.get_content_type(), payload))
    return out


async def _members() -> list[MemberId]:
    return [MEMBER]


def _engine(
    data_dir: Path, gmail: FakeGmail, clock: FakeClock, driver: FakeDriver, reacher_url: str
) -> Engine:
    configs = StaticConfigProvider(
        [
            asha_config(
                outreach={"reacher_url": reacher_url},
                caps={"email_spacing_seconds_min": 0, "email_spacing_seconds_max": 0},
            )
        ]
    )
    holder: dict[str, MailConnector] = {}
    engine = build_engine(
        EngineSettings(data_dir=data_dir),
        configs=configs,
        driver=driver,
        secrets=gmail.secrets(MEMBER),
        mail=lambda member_id: holder.get(member_id),
        clock=clock,
        sleeper=_no_sleep,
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


@pytest.fixture
def reacher_url() -> Iterator[str]:
    """Reacher on 127.0.0.1: the poster's mailbox exists, the domain is not catch-all."""
    with serve_reacher(FakeReacher(mailboxes={POSTER: "safe"})) as url:
        yield url


@pytest.fixture
async def outreach(
    tmp_path: Path,
    gmail: FakeGmail,
    reacher_url: str,
    asha_profile: Profile,
) -> AsyncIterator[Outreach]:
    clock = FakeClock(utc_now())
    driver = FakeDriver()
    data_dir = tmp_path / "data"
    engine = _engine(data_dir, gmail, clock, driver, reacher_url)
    await engine.prepare(migrate=True)
    await engine.fact_banks.save(rich_bank(MEMBER))
    await engine.profiles.save(asha_profile)
    runtime = EngineRuntime(engine, members=_members)
    try:
        yield Outreach(engine, runtime, gmail, clock, driver, reacher_url, data_dir)
    finally:
        await engine.close()


def _opt_out_reply(first: EmailMessage, at: datetime) -> EmailMessage:
    reply = EmailMessage()
    reply["From"] = f"Priya Raman <{POSTER}>"
    reply["To"] = "asha.test@example.com"
    reply["Subject"] = f"Re: {first['Subject']}"
    reply["Message-ID"] = "<reply-1@acmerobotics.example>"
    reply["In-Reply-To"] = str(first["Message-ID"])
    reply["References"] = str(first["Message-ID"])
    reply["Date"] = at.strftime("%a, %d %b %Y %H:%M:%S +0000")
    reply.set_content("Please remove me from your list and do not contact me again.")
    return reply


async def test_email_me_post_to_one_send_one_follow_up_and_a_permanent_opt_out(
    outreach: Outreach,
) -> None:
    opp = await outreach.email_me("7300000000000000001")
    outreach.script()

    # The outreach tick: contact found in the post, verified, genuine, the resume
    # tailored for this post (O3), drafted, sent with the resume attached.
    assert await outreach.tick(ScheduledModule.FOLLOW_UPS) == "ran"
    [first] = outreach.to_poster()
    assert first["Subject"] == DRAFT.subject
    body = first.get_body(preferencelist=("plain",))
    assert body is not None
    assert "2,000 requests per second" in body.get_content()
    assert "I've attached my resume." in body.get_content()
    stored = await outreach.engine.store.get(MEMBER, opp.id)
    assert stored is not None
    assert stored.state is LifecycleState.SUBMITTED  # the email application went out
    # The attachment is the ATS loop's chosen, parse-checked resume for this post (C10).
    provenance = await outreach.engine.provenance.get(MEMBER, opp.id)
    assert provenance is not None
    [(name, content_type, payload)] = _attachments(first)
    assert content_type == "application/pdf"
    assert name == Path(provenance.artifact.path).name
    assert hashlib.sha256(payload).hexdigest() == provenance.artifact.sha256
    assert stored.resume_sha256 == provenance.artifact.sha256
    outreach.driver.assert_exhausted()

    # Exactly once: a second run sends nothing (sent log + idempotency key, R1).
    assert await outreach.tick(ScheduledModule.FOLLOW_UPS) == "ran"
    assert len(outreach.to_poster()) == 1

    # The one follow-up after five days with no reply, on the same thread (O5).
    outreach.clock.advance(days=5, hours=1)
    assert await outreach.tick(ScheduledModule.FOLLOW_UPS) == "ran"
    first_mail, follow = outreach.to_poster()
    assert follow["In-Reply-To"] == first_mail["Message-ID"]
    assert follow["Subject"] == f"Re: {DRAFT.subject}"
    assert await outreach.tick(ScheduledModule.FOLLOW_UPS) == "ran"
    assert len(outreach.to_poster()) == 2  # never a second follow-up

    # The contact opts out; the mail monitor tick suppresses the address (O6, BF23).
    outreach.gmail.deliver(_opt_out_reply(first, outreach.clock()), received_at=outreach.clock())
    assert await outreach.tick(ScheduledModule.MAIL_MONITOR) == "ran"
    assert await SuppressionRepository(outreach.engine.db, MEMBER).is_suppressed(POSTER)
    [event] = await InboxRepository(outreach.engine.db, MEMBER).list()
    assert event.classification is MessageClass.OPT_OUT
    assert event.opportunity_id == opp.id

    # A restart: a fresh engine on the same database honours the opt-out (O6, S6).
    await outreach.engine.close()
    again = _engine(
        outreach.data_dir, outreach.gmail, outreach.clock, FakeDriver(), outreach.reacher_url
    )
    outreach.engine = again
    outreach.runtime = EngineRuntime(again, members=_members)
    # The same poster hires again, for another role.
    second = await outreach.email_me("7300000000000000002", "Platform Engineer")
    report = await again.outreach.tick(MEMBER)
    [result] = report.first_emails
    assert result.status is PipelineStatus.SKIPPED
    assert "suppressed" in result.detail
    assert len(outreach.to_poster()) == 2
    # The sender refuses it too: the per-campaign sent log survived the restart, so the
    # same person is never emailed twice per campaign (O7) ...
    sender = again.outreach.sender(MEMBER)
    assert sender is not None
    out = await sender.send(
        SendRequest(
            member_id=MEMBER,
            opportunity_id=second.id,
            contact_id=contact_id_for(MEMBER, POSTER),
            subject="Hello again",
            body="Just checking in.",
        )
    )
    assert out.status is SendStatus.DUPLICATE
    # ... and the policy layer itself refuses the address: it reads the same suppression
    # rows on every send_email authorisation, whoever asks (S6).
    with pytest.raises(PolicyRefused) as refused:
        await again.policy.authorize(
            SideEffectRequest(
                kind=SideEffectKind.SEND_EMAIL,
                member_id=MEMBER,
                module=ModuleName.OUTREACH,
                opportunity_id=second.id,
                idempotency_key=IdempotencyKey.for_email(MEMBER, "c-direct", "default", 0),
                charges=[BudgetCharge(kind=BudgetKind.EMAILS_PER_DAY)],
                recipient=POSTER,
                reason="direct policy check",
            )
        )
    assert refused.value.refusal is PolicyRefusal.SUPPRESSED
    assert len(outreach.to_poster()) == 2


async def test_an_interrupted_send_stays_uncertain_after_a_restart(outreach: Outreach) -> None:
    """R1/O5: a send that may have gone out (``sending`` when the process died) is
    reported as uncertain by a fresh engine, never retried, never a follow-up."""
    opp = await outreach.email_me("7300000000000000003")
    outreach.script()
    store = outreach.engine.outreach.store
    assert isinstance(store, SqlOutreachStore)
    # Run the pipeline up to the stored draft, then fake a crash mid-send.
    sender = outreach.engine.outreach.sender(MEMBER)
    assert sender is not None
    contact_id = contact_id_for(MEMBER, POSTER)
    key = sender.key_for(MEMBER, contact_id, 0)
    report = await outreach.engine.outreach.tick(MEMBER)
    assert report.first_emails[0].status is PipelineStatus.SENT
    sent = await store.get_message(MEMBER, key.value)
    assert sent is not None
    await store.save_message(
        sent.model_copy(update={"status": MessageStatus.SENDING, "sent_at": None})
    )

    await outreach.engine.close()
    fresh = _engine(
        outreach.data_dir, outreach.gmail, outreach.clock, FakeDriver(), outreach.reacher_url
    )
    outreach.engine = fresh
    fresh_sender = fresh.outreach.sender(MEMBER)
    assert fresh_sender is not None
    out = await fresh_sender.send(
        SendRequest(
            member_id=MEMBER,
            opportunity_id=opp.id,
            contact_id=contact_id,
            subject=DRAFT.subject,
            body="Hello",
        )
    )
    assert out.status is SendStatus.REFUSED
    assert out.detail.startswith("uncertain"), out.detail
    assert len(outreach.to_poster()) == 1
    stored: OutreachMessage | None = await fresh.outreach.store.get_message(MEMBER, key.value)
    assert stored is not None
    assert stored.status is MessageStatus.SENDING


async def test_the_follow_up_is_still_due_after_a_restart(outreach: Outreach) -> None:
    """O5: the first email is in the durable sent log, so a fresh engine sends its one
    follow-up when it is due (an in-memory store forgot it on every restart)."""
    await outreach.email_me("7300000000000000004")
    outreach.script()
    assert await outreach.tick(ScheduledModule.FOLLOW_UPS) == "ran"
    [first] = outreach.to_poster()

    await outreach.engine.close()
    fresh = _engine(
        outreach.data_dir, outreach.gmail, outreach.clock, FakeDriver(), outreach.reacher_url
    )
    outreach.engine = fresh
    outreach.runtime = EngineRuntime(fresh, members=_members)
    outreach.clock.advance(days=5, hours=1)
    assert await outreach.tick(ScheduledModule.FOLLOW_UPS) == "ran"
    _, follow = outreach.to_poster()
    assert follow["In-Reply-To"] == first["Message-ID"]
    assert await outreach.tick(ScheduledModule.FOLLOW_UPS) == "ran"
    assert len(outreach.to_poster()) == 2


async def test_a_draft_with_an_inflating_word_is_refused_and_never_sent(
    outreach: Outreach,
) -> None:
    """C3/BF8/QA1: the outreach check alone passes this draft (its facts and numbers are
    cited), but the resume module's machine fabrication check refuses "world class
    expert", which none of the member's facts use. Nothing is sent; the job waits for
    the member."""
    opp = await outreach.email_me("7300000000000000005")
    inflated = DraftOutput(
        subject="Backend Engineer role at Acme Robotics",
        paragraphs=[
            DraftParagraph(
                text="As a world class expert I built a FastAPI service handling 2,000 "
                "requests per second.",
                fact_ids=["bullet-1"],
            )
        ],
    )
    outreach.script(inflated)

    report = await outreach.engine.outreach.tick(MEMBER)

    [result] = report.first_emails
    assert result.status is PipelineStatus.PARKED, result.detail
    assert "truthfulness check" in result.detail
    assert "banned_word" in result.detail
    assert outreach.to_poster() == []
    stored = await outreach.engine.store.get(MEMBER, opp.id)
    assert stored is not None
    assert stored.parked is not None
    assert stored.parked.reason is ParkReason.OTHER
    assert stored.state is not LifecycleState.SUBMITTED
