"""Outreach on the engine, for every member: the "email me" pipeline, the one follow-up,
reply handling and the ``send_email`` tool (O1-O7, S6, BF23, BF24, R1, ADR-0006).

:class:`EngineOutreach` builds one member's outreach parts from the member's config and
mailbox, all on the durable :class:`~snoozehire.outreach.sql_store.SqlOutreachStore`:

* **first emails** (the ``follow_ups`` schedule, the outreach module's tick): every
  screened "email me" opportunity, oldest first and up to the daily email cap, runs
  through :class:`~snoozehire.outreach.pipeline.OutreachPipeline`: the address in the
  post or a pattern guess, verified by the member's Reacher (O1, BF24; catch-all is
  unverified and parks), the genuineness check (O2), the tailored resume to attach (O3:
  the job workflow's ATS loop for this opportunity, C5-C10), a fact-only draft checked
  by the outreach check and the resume module's machine fabrication check (O3, QA1,
  C3, BF8), then one gated send (O4);
* **follow-ups** (same tick): :class:`~snoozehire.outreach.followups.FollowUpRunner`
  sends the single follow-up of every first email that got no reply in N days (O5);
* **replies** (the ``mail_monitor`` schedule, first step of
  :meth:`~snoozehire.app.modules.EngineModules.run_mail`):
  :class:`~snoozehire.outreach.replies.ReplyProcessor` reads replies read-only (M4),
  classifies them, suppresses opt-outs and bounces for good (O6), applies the bounce
  auto-pause (S6) and writes the result back: inbox events, lifecycle moves (BF23).

:class:`MemberSendEmail` is the ``send_email`` MCP tool on the same per-member sender,
so the tool and the ticks share one sent log, send lock and suppression list. Every
send goes through :class:`~snoozehire.outreach.sender.OutreachSender`, which asks the
policy layer (kill switch, pauses, autonomy, caps, idempotency key) before SMTP.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from snoozehire.config.paths import member_dir
from snoozehire.contracts._base import MemberId, utc_now
from snoozehire.contracts.config import ConfigProvider, SnoozeHireConfig
from snoozehire.contracts.connectors import MailConnector, Notifier
from snoozehire.contracts.driver import BrainDriver
from snoozehire.contracts.errors import ConfigError, KillSwitchEngaged, ModulePaused
from snoozehire.contracts.jobs import (
    ApplyRouteKind,
    JobPosting,
    LifecycleState,
    Opportunity,
    OpportunityStore,
)
from snoozehire.contracts.policy import AuditSink, ModuleName, PolicyService
from snoozehire.contracts.resume import (
    ContactInfo,
    FactBankProvider,
    ProfileSource,
    ResumeArtifact,
)
from snoozehire.contracts.tools import SendEmailInput, SendEmailOutput, SendStatus, ToolContext
from snoozehire.driver.metered import MeteredDriver
from snoozehire.outreach.drafting import OutreachDrafter
from snoozehire.outreach.finder import ContactFinder
from snoozehire.outreach.followups import FollowUpResult, FollowUpRunner
from snoozehire.outreach.pipeline import OutreachPipeline, PipelineResult
from snoozehire.outreach.reacher import ReacherClient
from snoozehire.outreach.replies import ReplyOutcome, ReplyProcessor
from snoozehire.outreach.sender import OutreachSender, Sleeper
from snoozehire.outreach.settings import OutreachSettings
from snoozehire.outreach.store import OutreachStore
from snoozehire.outreach.tool import SendEmailTool
from snoozehire.spine.workflow import JobWorkflow
from snoozehire.store.db import Database
from snoozehire.store.repositories import InboxRepository
from snoozehire.tailoring import MachineFabricationChecker
from snoozehire.tailoring.cover_letter import LETTER_WORDS

__all__ = [
    "EngineOutreach",
    "FinderFactory",
    "MemberSendEmail",
    "OutreachTickReport",
    "draft_checker",
]

_log = logging.getLogger(__name__)

type FinderFactory = Callable[[SnoozeHireConfig], AbstractAsyncContextManager[ContactFinder]]
"""Opens the contact finder for one tick of one member (its verifier is closed after)."""

_FIRST_EMAIL_STATES = (LifecycleState.SCREENED_ELIGIBLE, LifecycleState.PREPARED)
_PAGE = 200
_STOP_PREFIXES = ("kill_switch", "paused", "cap_reached", "autonomy_off", "send_lock_busy")


@dataclass(slots=True)
class OutreachTickReport:
    """What one outreach tick did for one member (H5)."""

    member_id: MemberId
    first_emails: list[PipelineResult] = field(default_factory=list[PipelineResult])
    follow_ups: list[FollowUpResult] = field(default_factory=list[FollowUpResult])


class _MemberProfiles:
    """The member's own contact details for the signature (ON3), from the profile."""

    def __init__(self, profiles: ProfileSource) -> None:
        self._profiles = profiles

    async def contact_info(self, member_id: str) -> ContactInfo | None:
        profile = await self._profiles.latest(member_id)
        return profile.contact if profile is not None else None


class _TailoredResumes:
    """The resume an "email me" message attaches (O3): the job workflow's chosen,
    parse-checked version for the opportunity, tailored now when it has none yet (C5-C10).
    ``guard`` is the outreach kill switch and pause check (H7)."""

    def __init__(self, workflow: JobWorkflow, guard: Callable[[], Awaitable[None]]) -> None:
        self._workflow = workflow
        self._guard = guard

    async def resume_for(self, member_id: str, opportunity_id: str) -> ResumeArtifact:
        provenance = await self._workflow.prepare_resume(
            member_id, opportunity_id, guard=self._guard
        )
        return provenance.artifact


def draft_checker(posting: JobPosting, clock: Callable[[], datetime]) -> MachineFabricationChecker:
    """The resume module's machine fabrication check (C3, BF8, QA1) for an outreach
    draft to ``posting``: claims (titles, dates, skills, numbers) and inflating words
    are checked as on a resume, while letter words and the post's company and role
    carry no claim, as for a cover letter (C9)."""
    names = [*posting.company.split(), *posting.title.split()]
    return MachineFabricationChecker(
        min_overlap=0.4,
        allowed_words=[*LETTER_WORDS, *names],
        reference_date=clock().date(),
    )


def _stops_batch(result: PipelineResult) -> bool:
    out = result.send
    return (
        out is not None
        and out.status is SendStatus.REFUSED
        and out.detail.startswith(_STOP_PREFIXES)
    )


class EngineOutreach:
    """Every member's outreach parts on the engine (see the module docstring)."""

    def __init__(
        self,
        *,
        db: Database,
        policy: PolicyService,
        opportunities: OpportunityStore,
        configs: ConfigProvider,
        mail: Callable[[MemberId], MailConnector | None],
        fact_banks: FactBankProvider,
        profiles: ProfileSource,
        outreach: OutreachStore,
        driver: BrainDriver,
        data_dir: Path,
        audit: AuditSink | None = None,
        notifier: Notifier | None = None,
        clock: Callable[[], datetime] = utc_now,
        sleeper: Sleeper = asyncio.sleep,
        finder: FinderFactory | None = None,
        workflow: JobWorkflow | None = None,
    ) -> None:
        self._db = db
        self._policy = policy
        self._opportunities = opportunities
        self._configs = configs
        self._mail = mail
        self._fact_banks = fact_banks
        self._profiles = _MemberProfiles(profiles)
        self._outreach = outreach
        self._driver = driver
        self._data_dir = data_dir
        self._audit = audit
        self._notifier = notifier
        self._clock = clock
        self._sleep = sleeper
        self._finder: FinderFactory = finder or self._default_finder
        self._workflow = workflow
        self._senders: dict[MemberId, tuple[OutreachSettings, MailConnector, OutreachSender]] = {}

    @property
    def store(self) -> OutreachStore:
        """The durable contacts, sent log and suppression list (O6, R1)."""
        return self._outreach

    # ------------------------------------------------------------------ parts

    def settings(self, member_id: MemberId) -> OutreachSettings | None:
        """The member's outreach settings, or None when the config cannot send mail."""
        try:
            return OutreachSettings.from_config(
                self._configs.get(member_id), lock_dir=member_dir(self._data_dir, member_id)
            )
        except (ValueError, ConfigError):
            return None

    def sender(self, member_id: MemberId) -> OutreachSender | None:
        """The member's gated sender, or None when mail is not set up. One sender per
        member and settings, so the tool and the ticks share its send lock (O4)."""
        connector = self._mail(member_id)
        settings = self.settings(member_id) if connector is not None else None
        if connector is None or settings is None:
            return None
        cached = self._senders.get(member_id)
        if cached is not None and cached[0] == settings and cached[1] is connector:
            return cached[2]
        sender = OutreachSender(
            policy=self._policy,
            store=self._outreach,
            mail=connector,
            settings=settings,
            opportunities=self._opportunities,
            audit=self._audit,
            clock=self._clock,
            sleeper=self._sleep,
        )
        self._senders[member_id] = (settings, connector, sender)
        return sender

    @asynccontextmanager
    async def _default_finder(self, config: SnoozeHireConfig) -> AsyncGenerator[ContactFinder]:
        """The member's Reacher (``outreach.reacher_url``) as the verifier; without one,
        published addresses stay unverified and pattern guesses are not tried (O1)."""
        url = config.outreach.reacher_url
        if not url:
            yield ContactFinder(None, sleeper=self._sleep)
            return
        async with ReacherClient(url) as client:
            yield ContactFinder(client, sleeper=self._sleep)

    async def _guard(self, member_id: MemberId) -> None:
        """Stop a model step at once on the kill switch or an outreach pause (H7)."""
        if await self._policy.kill_switch.is_engaged(member_id):
            msg = "outreach stopped: the kill switch is engaged"
            raise KillSwitchEngaged(msg)
        reason = await self._policy.paused_reason(member_id, ModuleName.OUTREACH)
        if reason is not None:
            raise ModulePaused(ModuleName.OUTREACH.value, reason.value)

    def _drafter(self, config: SnoozeHireConfig, opp: Opportunity) -> OutreachDrafter:
        """The draft step on a metered driver (T7 budgets, kill switch before each
        step), checked by the outreach check and the machine fabrication check (QA1)."""
        member_id = config.member_id

        async def guard() -> None:
            await self._guard(member_id)

        metered = MeteredDriver(
            self._driver,
            self._policy,
            member_id=member_id,
            opportunity_id=opp.id,
            budgets=config.budgets,
            known_portal=True,
            guard=guard,
        )
        return OutreachDrafter(metered, checker=draft_checker(opp.posting, self._clock))

    def _resumes(self, member_id: MemberId) -> _TailoredResumes | None:
        """The tailored-resume source of the member's first emails (O3)."""
        if self._workflow is None:
            return None

        async def guard() -> None:
            await self._guard(member_id)

        return _TailoredResumes(self._workflow, guard)

    # ------------------------------------------------------------------ first emails

    async def due_first_emails(self, member_id: MemberId, limit: int) -> list[Opportunity]:
        """Screened "email me" opportunities waiting for their first email, oldest first."""
        due: list[Opportunity] = []
        offset = 0
        while len(due) < limit:
            rows = await self._opportunities.list_for_member(
                member_id,
                states=_FIRST_EMAIL_STATES,
                parked=False,
                limit=_PAGE,
                offset=offset,
                oldest_first=True,
            )
            due.extend(o for o in rows if o.posting.apply_route.kind is ApplyRouteKind.EMAIL)
            if len(rows) < _PAGE:
                break
            offset += _PAGE
        return due[:limit]

    async def send_first_emails(self, member_id: MemberId) -> list[PipelineResult]:
        """Run the pipeline for every due "email me" opportunity (O1-O4). Stops early on
        the kill switch, a pause or a cap, since every later send would be refused."""
        sender = self.sender(member_id)
        if sender is None or not sender.settings.enabled:
            return []
        config = self._configs.get(member_id)
        due = await self.due_first_emails(member_id, config.caps.emails_per_day)
        results: list[PipelineResult] = []
        if not due:
            return results
        resumes = self._resumes(member_id)
        async with self._finder(config) as finder:
            for opp in due:
                pipeline = OutreachPipeline(
                    opportunities=self._opportunities,
                    store=self._outreach,
                    finder=finder,
                    drafter=self._drafter(config, opp),
                    sender=sender,
                    fact_banks=self._fact_banks,
                    profiles=self._profiles,
                    resumes=resumes,
                )
                try:
                    result = await pipeline.run(member_id, opp.id)
                except (KillSwitchEngaged, ModulePaused) as exc:
                    _log.warning("outreach for %s stopped: %s", member_id, exc.message)
                    break
                except Exception:  # one broken opportunity never stops the others
                    _log.exception("outreach pipeline failed for %s/%s", member_id, opp.id)
                    continue
                results.append(result)
                if _stops_batch(result):
                    break
        return results

    # ------------------------------------------------------------------ follow-ups

    async def send_follow_ups(self, member_id: MemberId) -> list[FollowUpResult]:
        """Send the one follow-up of every first email that is due (O5)."""
        sender = self.sender(member_id)
        if sender is None or not sender.settings.enabled:
            return []
        runner = FollowUpRunner(
            store=self._outreach,
            sender=sender,
            opportunities=self._opportunities,
            profiles=self._profiles,
            clock=self._clock,
        )
        return await runner.run(member_id)

    # ------------------------------------------------------------------ replies

    async def process_replies(self, member_id: MemberId) -> list[ReplyOutcome]:
        """Read replies to outreach email, act on them and store the inbox events (O6,
        S6, BF23)."""
        connector = self._mail(member_id)
        settings = self.settings(member_id) if connector is not None else None
        if connector is None or settings is None:
            return []
        processor = ReplyProcessor(
            store=self._outreach,
            policy=self._policy,
            settings=settings,
            opportunities=self._opportunities,
            driver=self._driver,
            notifiers=[self._notifier] if self._notifier is not None else [],
            clock=self._clock,
        )
        outcomes = await processor.poll(member_id, connector)
        inbox = InboxRepository(self._db, member_id)
        for outcome in outcomes:
            await inbox.add(outcome.event)
        return outcomes

    # ------------------------------------------------------------------ schedules (H1)

    async def tick(self, member_id: MemberId) -> OutreachTickReport:
        """One outreach run for one member: first emails, then due follow-ups."""
        report = OutreachTickReport(member_id=member_id)
        report.first_emails = await self.send_first_emails(member_id)
        report.follow_ups = await self.send_follow_ups(member_id)
        return report

    async def outreach_tick(
        self, member_id: MemberId, scheduled_at: datetime
    ) -> OutreachTickReport:
        """The outreach module's scheduled run (``schedules.follow_ups``); its report
        goes to the run log (H5)."""
        report = await self.tick(member_id)
        _log.info(
            "outreach %s at %s: %d first email(s), %d follow-up(s)",
            member_id,
            scheduled_at.isoformat(),
            len(report.first_emails),
            len(report.follow_ups),
        )
        return report


class MemberSendEmail:
    """``ToolHandler[SendEmailInput, SendEmailOutput]`` dispatching to the caller's own
    member (TM2): the token's member decides the mailbox, never the tool input."""

    def __init__(
        self,
        outreach: EngineOutreach,
        *,
        fact_banks: FactBankProvider,
        profiles: ProfileSource,
    ) -> None:
        self._outreach = outreach
        self._fact_banks = fact_banks
        self._profiles = profiles

    @property
    def outreach_store(self) -> OutreachStore:
        """The durable contacts, sent log and suppressions behind the tool (O6, R1)."""
        return self._outreach.store

    async def _contact(self, member_id: str) -> ContactInfo | None:
        profile = await self._profiles.latest(member_id)
        return profile.contact if profile is not None else None

    async def __call__(self, ctx: ToolContext, args: SendEmailInput, /) -> SendEmailOutput:
        """Send for the token's member only, or refuse when mail is not set up."""
        sender = self._outreach.sender(ctx.claims.member_id)
        if sender is None:
            return SendEmailOutput(
                status=SendStatus.REFUSED, detail="mail is not set up for this member"
            )
        tool = SendEmailTool(sender, fact_banks=self._fact_banks, member_contact=self._contact)
        return await tool(ctx, args)
