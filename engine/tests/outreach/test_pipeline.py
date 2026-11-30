"""Stage 7 exit criterion on fixtures: a hiring post becomes a verified, sent email with a
follow-up scheduled, and a scam post is refused (D1-D5, O1-O5, S6, QA1).

Everything is offline: the LinkedIn pages are fixtures, Reacher is a fake on
127.0.0.1, the mail connector records sends, and the model is a scripted FakeDriver.
"""

from __future__ import annotations

import random
from collections.abc import AsyncGenerator
from dataclasses import dataclass

import pytest

from snoozehire.collector.classifier import PostClassifier
from snoozehire.collector.collector import PostCollector
from snoozehire.collector.linkedin import FixturePageSource, Pacing
from snoozehire.collector.routing import PostRouter
from snoozehire.collector.store import InMemoryPostStore, PostRoute
from snoozehire.contracts.config import SnoozeHireConfig
from snoozehire.contracts.driver import FakeDriver, StepKind, StepResult
from snoozehire.contracts.errors import KillSwitchEngaged, Parked, SnoozeHireError
from snoozehire.contracts.jobs import (
    ApplyRoute,
    ApplyRouteKind,
    JobPosting,
    LifecycleState,
    ParkReason,
    ScreeningDecision,
    SourceKind,
    SourceRef,
)
from snoozehire.contracts.policy import BudgetKind
from snoozehire.contracts.resume import ContactInfo, FactBank, OutputFormat, ResumeArtifact
from snoozehire.contracts.tools import SendStatus
from snoozehire.outreach.drafting import OPT_OUT_LINE, DraftOutput, DraftParagraph, OutreachDrafter
from snoozehire.outreach.finder import ContactFinder
from snoozehire.outreach.followups import FollowUpRunner
from snoozehire.outreach.models import (
    MessageStatus,
    Suppression,
    SuppressionReason,
    VerificationStatus,
)
from snoozehire.outreach.pipeline import (
    LinkedInProfileLookup,
    OutreachPipeline,
    PipelineStatus,
    ResumeSource,
)
from snoozehire.outreach.reacher import ReacherClient
from snoozehire.outreach.sender import OutreachSender
from snoozehire.outreach.settings import OutreachSettings
from snoozehire.outreach.store import InMemoryOutreachStore
from tests.contracts.fakes import InMemoryOpportunityStore, InMemoryPolicy
from tests.outreach.helpers import (
    FakeClock,
    FakeMailConnector,
    FakeReacher,
    RecordingSleeper,
    StaticFactBanks,
    StaticProfiles,
    fixture_text,
    serve_reacher,
)
from tests.outreach.scripts import classify_fixture_post

MEMBER = "asha"
ACME_POST = "7300000000000000001"
STARK_POST = "7300000000000000008"
SCAM_POST = "7300000000000000005"

GOOD_DRAFT = DraftOutput(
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

RESUME = ResumeArtifact(
    path="members/asha/resumes/acme-backend.pdf",
    sha256="0" * 64,
    format=OutputFormat.PDF,
    page_count=1,
)


@dataclass(slots=True)
class World:
    clock: FakeClock
    policy: InMemoryPolicy
    opportunities: InMemoryOpportunityStore
    posts: InMemoryPostStore
    store: InMemoryOutreachStore
    mail: FakeMailConnector
    driver: FakeDriver
    reacher: FakeReacher
    collector: PostCollector
    pipeline: OutreachPipeline
    sender: OutreachSender
    followups: FollowUpRunner
    profile_pages: FixturePageSource
    finder: ContactFinder
    fact_banks: StaticFactBanks
    profiles: StaticProfiles

    def pipeline_with(self, resumes: ResumeSource) -> OutreachPipeline:
        """The same pipeline, attaching what ``resumes`` gives (O3)."""
        return OutreachPipeline(
            opportunities=self.opportunities,
            store=self.store,
            finder=self.finder,
            drafter=OutreachDrafter(self.driver),
            sender=self.sender,
            fact_banks=self.fact_banks,
            profiles=self.profiles,
            resumes=resumes,
        )


@pytest.fixture
async def world(asha_fact_bank: FactBank, asha_contact: ContactInfo) -> AsyncGenerator[World]:
    clock = FakeClock()
    policy = InMemoryPolicy(
        limits={BudgetKind.EMAILS_PER_DAY: 25, BudgetKind.CONTACTS_PER_COMPANY: 2}
    )
    opportunities = InMemoryOpportunityStore()
    posts = InMemoryPostStore()
    store = InMemoryOutreachStore()
    mail = FakeMailConnector(clock=clock)
    driver = FakeDriver()
    driver.queue(*([classify_fixture_post] * 30), kind=StepKind.CLASSIFY_POST)
    reacher = FakeReacher(
        mailboxes={
            "priya.raman@acmerobotics.example": "safe",
            "pepper@starkindustries.example": "safe",
        }
    )
    config = SnoozeHireConfig.model_validate(
        {"member_id": MEMBER, "mail": {"enabled": True, "address": "asha.test@example.com"}}
    )
    settings = OutreachSettings.from_config(config)
    sender = OutreachSender(
        policy=policy,
        store=store,
        mail=mail,
        settings=settings,
        opportunities=opportunities,
        clock=clock,
        sleeper=RecordingSleeper(clock),
        rng=random.Random(3),  # noqa: S311 - deterministic test jitter
    )
    collector = PostCollector(
        pages=FixturePageSource(
            {"/search/results/content/": fixture_text("linkedin_search_hiring.html")}
        ),
        policy=policy,
        store=posts,
        classifier=PostClassifier(driver),
        router=PostRouter(opportunities),
        pacing=Pacing(min_s=0, max_s=0),
        clock=clock,
    )
    profile_pages = FixturePageSource(
        {"/in/priya-raman-example": fixture_text("linkedin_profile.html")}
    )
    profiles = StaticProfiles(MEMBER, asha_contact)
    with serve_reacher(reacher) as url:
        async with ReacherClient(url) as client:
            finder = ContactFinder(client, sleeper=RecordingSleeper(), spacing_s=0)
            fact_banks = StaticFactBanks(asha_fact_bank)
            pipeline = OutreachPipeline(
                opportunities=opportunities,
                store=store,
                finder=finder,
                drafter=OutreachDrafter(driver),
                sender=sender,
                fact_banks=fact_banks,
                profiles=profiles,
                profile_lookup=LinkedInProfileLookup(
                    profile_pages, policy=policy, pacing=Pacing(min_s=0, max_s=0)
                ),
            )
            followups = FollowUpRunner(
                store=store,
                sender=sender,
                opportunities=opportunities,
                profiles=profiles,
                clock=clock,
            )
            yield World(
                clock,
                policy,
                opportunities,
                posts,
                store,
                mail,
                driver,
                reacher,
                collector,
                pipeline,
                sender,
                followups,
                profile_pages,
                finder,
                fact_banks,
                profiles,
            )


async def screen_eligible(world: World, opportunity_id: str) -> None:
    """What the screening module does before outreach runs (A4)."""
    await world.opportunities.record_screening(
        MEMBER,
        opportunity_id,
        ScreeningDecision(eligible=True, outcome=LifecycleState.SCREENED_ELIGIBLE),
    )


async def collected(world: World) -> dict[str, str | None]:
    report = await world.collector.scan(MEMBER, queries=["hiring backend engineer"])
    return {d.post_id: d.opportunity_id for d in report.decisions}


# --------------------------------------------------------------------------- exit criterion


async def test_hiring_post_becomes_a_verified_sent_email_with_a_follow_up(world: World) -> None:
    opp_ids = await collected(world)
    acme_id = opp_ids[ACME_POST]
    assert acme_id is not None
    await screen_eligible(world, acme_id)
    world.driver.queue(StepResult.ok(GOOD_DRAFT), kind=StepKind.DRAFT_OUTREACH)

    result = await world.pipeline.run(MEMBER, acme_id, resume=RESUME)

    assert result.status is PipelineStatus.SENT, result.detail
    # Verified with Reacher (catch-all probe first) and genuine (profile + domain).
    assert result.contact is not None
    assert result.contact.verified
    assert result.contact.genuine
    assert world.reacher.requests[-1] == "priya.raman@acmerobotics.example"
    assert world.profile_pages.requests == [("https://www.linkedin.com/in/priya-raman-example", 0)]
    # Exactly one email, to the poster, with the tailored resume, fact-only body.
    [sent] = world.mail.delivered
    assert sent.to == "priya.raman@acmerobotics.example"
    assert sent.attachments == [RESUME.path]
    assert sent.subject == GOOD_DRAFT.subject
    assert sent.body_text.startswith("Hi Priya,")
    assert "2,000 requests per second" in sent.body_text
    assert "Asha Test" in sent.body_text
    assert OPT_OUT_LINE in sent.body_text
    # The draft step was tool-less and saw the post only as untrusted data.
    draft_spec = next(s for s in world.driver.calls if s.kind is StepKind.DRAFT_OUTREACH)
    assert draft_spec.tools == []
    assert draft_spec.untrusted_keys == ["post"]
    # Tracker: the email application counts as submitted; the follow-up is scheduled.
    opp = await world.opportunities.get(MEMBER, acme_id)
    assert opp is not None
    assert opp.state is LifecycleState.SUBMITTED
    first = await world.store.find_message_by_message_id(MEMBER, sent.message_id)
    assert first is not None
    assert first.status is MessageStatus.SENT
    assert first.follow_up_due_at is not None
    assert (first.follow_up_due_at - world.clock.now).days == 5

    # Five days later, with no reply, the one follow-up goes out on the same thread.
    assert await world.followups.due(MEMBER) == []
    world.clock.advance(days=5, minutes=1)
    [follow] = await world.followups.run(MEMBER)
    assert follow.output.status is SendStatus.SENT
    assert world.mail.delivered[-1].in_reply_to == sent.message_id
    assert world.mail.delivered[-1].subject == f"Re: {GOOD_DRAFT.subject}"
    assert await world.followups.run(MEMBER) == []  # only one follow-up, ever (O5)


async def test_scam_post_is_never_acted_on(world: World) -> None:
    opp_ids = await collected(world)
    record = await world.posts.get(MEMBER, SCAM_POST)
    assert record is not None
    assert record.decision.route is PostRoute.SKIP_SCAM
    scam_id = opp_ids[SCAM_POST]
    assert scam_id is not None
    result = await world.pipeline.run(MEMBER, scam_id, resume=RESUME)
    assert result.status in {PipelineStatus.SKIPPED, PipelineStatus.NOT_READY}
    assert world.mail.attempts == []
    assert world.reacher.requests == []


async def test_unscreened_opportunity_is_not_emailed(world: World) -> None:
    opp_ids = await collected(world)
    acme_id = opp_ids[ACME_POST]
    assert acme_id is not None
    result = await world.pipeline.run(MEMBER, acme_id, resume=RESUME)
    assert result.status is PipelineStatus.NOT_READY
    assert world.mail.attempts == []


async def test_rerun_after_sending_sends_nothing(world: World) -> None:
    opp_ids = await collected(world)
    acme_id = opp_ids[ACME_POST]
    assert acme_id is not None
    await screen_eligible(world, acme_id)
    world.driver.queue(StepResult.ok(GOOD_DRAFT), kind=StepKind.DRAFT_OUTREACH)
    assert (await world.pipeline.run(MEMBER, acme_id, resume=RESUME)).status is PipelineStatus.SENT
    again = await world.pipeline.run(MEMBER, acme_id, resume=RESUME)
    assert again.status is PipelineStatus.ALREADY_SENT
    assert len(world.mail.delivered) == 1


# --------------------------------------------------------------------------- branches


async def test_catch_all_address_is_parked_until_the_member_approves(world: World) -> None:
    opp_ids = await collected(world)
    acme_id = opp_ids[ACME_POST]
    assert acme_id is not None
    await screen_eligible(world, acme_id)
    world.reacher.catch_all.add("acmerobotics.example")

    parked = await world.pipeline.run(MEMBER, acme_id, resume=RESUME)

    assert parked.status is PipelineStatus.PARKED
    assert parked.contact is not None
    assert parked.contact.verification is not None
    assert parked.contact.verification.status is VerificationStatus.CATCH_ALL
    opp = await world.opportunities.get(MEMBER, acme_id)
    assert opp is not None
    assert opp.parked is not None
    assert opp.parked.reason is ParkReason.UNVERIFIED_CONTACT
    assert world.mail.attempts == []

    # The member approves the address in the console and resolves the park (H9).
    await world.store.save_contact(parked.contact.model_copy(update={"member_approved": True}))
    await world.opportunities.unpark(MEMBER, acme_id, resolution="address approved")
    world.driver.queue(StepResult.ok(GOOD_DRAFT), kind=StepKind.DRAFT_OUTREACH)
    sent = await world.pipeline.run(MEMBER, acme_id, resume=RESUME)
    assert sent.status is PipelineStatus.SENT


async def test_genuineness_failure_skips_the_job(world: World) -> None:
    """O2: the poster's current company differs from the post's company."""
    await world.opportunities.upsert_posting(
        MEMBER,
        JobPosting(
            title="Backend Engineer",
            company="Acme Robotics",
            description="We're hiring backend engineers. Email me.",
            apply_route=ApplyRoute(kind=ApplyRouteKind.EMAIL),
            source_refs=[
                SourceRef(source=SourceKind.LINKEDIN_POST, source_job_id="7300000000000000077")
            ],
            extras={
                "poster_name": "Priya Raman",
                "poster_company": "Globex Systems",
                "contact_email": "priya.raman@acmerobotics.example",
            },
        ),
    )
    [opp] = await world.opportunities.list_for_member(MEMBER)
    await screen_eligible(world, opp.id)

    result = await world.pipeline.run(MEMBER, opp.id, resume=RESUME)

    assert result.status is PipelineStatus.SKIPPED
    assert "genuineness" in result.detail
    after = await world.opportunities.get(MEMBER, opp.id)
    assert after is not None
    assert after.state is LifecycleState.SCREENED_SKIPPED
    assert world.mail.attempts == []


async def test_pattern_guess_finds_the_obfuscated_poster(world: World) -> None:
    opp_ids = await collected(world)
    stark_id = opp_ids[STARK_POST]
    assert stark_id is not None
    await screen_eligible(world, stark_id)
    world.driver.queue(StepResult.ok(GOOD_DRAFT), kind=StepKind.DRAFT_OUTREACH)

    result = await world.pipeline.run(MEMBER, stark_id, resume=RESUME)

    assert result.status is PipelineStatus.SENT, result.detail
    assert world.mail.delivered[0].to == "pepper@starkindustries.example"


async def test_fabricated_draft_is_parked_not_sent(world: World) -> None:
    opp_ids = await collected(world)
    acme_id = opp_ids[ACME_POST]
    assert acme_id is not None
    await screen_eligible(world, acme_id)
    lie = DraftOutput(
        subject="Backend role",
        paragraphs=[
            DraftParagraph(text="I led a team of 12 Kubernetes engineers.", fact_ids=["bullet-1"])
        ],
    )
    world.driver.queue(StepResult.ok(lie), kind=StepKind.DRAFT_OUTREACH)

    result = await world.pipeline.run(MEMBER, acme_id, resume=RESUME)

    assert result.status is PipelineStatus.PARKED
    assert "truthfulness" in result.detail
    assert world.mail.attempts == []


class _Resumes:
    """A :class:`ResumeSource` that returns a fixed artifact or raises a fixed error."""

    def __init__(self, result: ResumeArtifact | SnoozeHireError) -> None:
        self.result = result
        self.calls: list[str] = []

    async def resume_for(self, member_id: str, opportunity_id: str) -> ResumeArtifact:
        del member_id
        self.calls.append(opportunity_id)
        if isinstance(self.result, SnoozeHireError):
            raise self.result
        return self.result


async def _eligible_acme(world: World) -> str:
    opp_ids = await collected(world)
    acme_id = opp_ids[ACME_POST]
    assert acme_id is not None
    await screen_eligible(world, acme_id)
    return acme_id


async def test_the_resume_source_supplies_the_attachment(world: World) -> None:
    """O3: without a resume given, the configured source's tailored resume is attached;
    it is asked only once the contact is verified and genuine."""
    acme_id = await _eligible_acme(world)
    resumes = _Resumes(RESUME)
    world.driver.queue(StepResult.ok(GOOD_DRAFT), kind=StepKind.DRAFT_OUTREACH)

    result = await world.pipeline_with(resumes).run(MEMBER, acme_id)

    assert result.status is PipelineStatus.SENT, result.detail
    assert resumes.calls == [acme_id]
    [sent] = world.mail.delivered
    assert sent.attachments == [RESUME.path]
    assert "I've attached my resume." in sent.body_text


async def test_no_tailored_resume_parks_the_job_and_sends_nothing(world: World) -> None:
    """O3: a resume the ATS loop cannot make (here: a fabrication-only loop) parks the
    job for the member; no draft is made and nothing is sent."""
    acme_id = await _eligible_acme(world)
    resumes = _Resumes(
        Parked(
            ParkReason.LOW_CONFIDENCE,
            "every version failed the truthfulness check",
            action="review the fact bank",
        )
    )

    result = await world.pipeline_with(resumes).run(MEMBER, acme_id)

    assert result.status is PipelineStatus.PARKED, result.detail
    assert "no tailored resume" in result.detail
    stored = await world.opportunities.get(MEMBER, acme_id)
    assert stored is not None
    assert stored.parked is not None
    assert stored.parked.reason is ParkReason.LOW_CONFIDENCE
    assert stored.parked.action == "review the fact bank"
    assert world.mail.attempts == []
    assert not any(s.kind is StepKind.DRAFT_OUTREACH for s in world.driver.calls)


async def test_a_failed_tailoring_step_is_retried_on_a_later_run(world: World) -> None:
    acme_id = await _eligible_acme(world)
    failing = _Resumes(SnoozeHireError("model step failed: timeout"))

    result = await world.pipeline_with(failing).run(MEMBER, acme_id)

    assert result.status is PipelineStatus.FAILED
    assert "not ready" in result.detail
    stored = await world.opportunities.get(MEMBER, acme_id)
    assert stored is not None
    assert stored.parked is None
    assert world.mail.attempts == []

    world.driver.queue(StepResult.ok(GOOD_DRAFT), kind=StepKind.DRAFT_OUTREACH)
    again = await world.pipeline_with(_Resumes(RESUME)).run(MEMBER, acme_id)
    assert again.status is PipelineStatus.SENT, again.detail


async def test_the_kill_switch_during_tailoring_stops_the_run(world: World) -> None:
    acme_id = await _eligible_acme(world)
    stopped = _Resumes(KillSwitchEngaged("outreach stopped: the kill switch is engaged"))
    with pytest.raises(KillSwitchEngaged):
        await world.pipeline_with(stopped).run(MEMBER, acme_id)
    assert world.mail.attempts == []


async def test_dry_run_keeps_the_draft_and_a_later_run_reuses_it(
    world: World, asha_fact_bank: FactBank, asha_contact: ContactInfo
) -> None:
    opp_ids = await collected(world)
    acme_id = opp_ids[ACME_POST]
    assert acme_id is not None
    await screen_eligible(world, acme_id)
    dry_settings = OutreachSettings(campaign="default", sender_domain="example.com", dry_run=True)
    dry_sender = OutreachSender(
        policy=world.policy,
        store=world.store,
        mail=world.mail,
        settings=dry_settings,
        opportunities=world.opportunities,
        clock=world.clock,
        sleeper=RecordingSleeper(),
    )
    finder = ContactFinder(None)
    contact_email = "priya.raman@acmerobotics.example"
    # A verifier-less finder leaves the address unchecked, so pre-approve it here.
    found = await finder.find(
        member_id=MEMBER,
        opportunity_id=acme_id,
        company="Acme Robotics",
        published_emails=[contact_email],
    )
    assert found.contact is not None
    await world.store.upsert_contact(found.contact.model_copy(update={"member_approved": True}))
    dry = OutreachPipeline(
        opportunities=world.opportunities,
        store=world.store,
        finder=finder,
        drafter=OutreachDrafter(world.driver),
        sender=dry_sender,
        fact_banks=StaticFactBanks(asha_fact_bank),
        profiles=StaticProfiles(MEMBER, asha_contact),
    )
    world.driver.queue(StepResult.ok(GOOD_DRAFT), kind=StepKind.DRAFT_OUTREACH)

    result = await dry.run(MEMBER, acme_id, resume=RESUME)

    assert result.status is PipelineStatus.DRY_RUN
    assert world.mail.attempts == []
    drafts_before = sum(1 for s in world.driver.calls if s.kind is StepKind.DRAFT_OUTREACH)

    real = await world.pipeline.run(MEMBER, acme_id, resume=RESUME)
    assert real.status is PipelineStatus.SENT
    drafts_after = sum(1 for s in world.driver.calls if s.kind is StepKind.DRAFT_OUTREACH)
    assert drafts_after == drafts_before  # the stored draft was reused


async def test_suppressed_poster_is_skipped(world: World) -> None:
    opp_ids = await collected(world)
    acme_id = opp_ids[ACME_POST]
    assert acme_id is not None
    await screen_eligible(world, acme_id)
    await world.store.suppress(
        Suppression(
            member_id=MEMBER,
            address="priya.raman@acmerobotics.example",
            reason=SuppressionReason.OPT_OUT,
        )
    )
    result = await world.pipeline.run(MEMBER, acme_id, resume=RESUME)
    assert result.status is PipelineStatus.SKIPPED
    assert world.mail.attempts == []


async def test_missing_contact_details_park_the_job(world: World) -> None:
    await world.opportunities.upsert_posting(
        MEMBER,
        JobPosting(
            title="Backend Engineer",
            company="Nameless Co",
            apply_route=ApplyRoute(kind=ApplyRouteKind.EMAIL),
            source_refs=[
                SourceRef(source=SourceKind.LINKEDIN_POST, source_job_id="7300000000000000078")
            ],
            extras={"poster_name": "Kim Lee"},
        ),
    )
    [opp] = await world.opportunities.list_for_member(MEMBER)
    await screen_eligible(world, opp.id)
    result = await world.pipeline.run(MEMBER, opp.id)
    assert result.status is PipelineStatus.PARKED
    assert "contact not found" in result.detail
