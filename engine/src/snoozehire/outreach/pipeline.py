"""The outreach pipeline for one "email me" opportunity (O1-O4, O7, D3, E2, S3).

Runs after screening marked the opportunity ``screened_eligible`` (A4, LOC1-LOC7):

1. **Find the contact** (O1): the address published in the post, else a verified
   pattern guess. No verified address -> park for the member (catch-all counts as
   unverified).
2. **Genuineness** (O2): the poster's current company (their LinkedIn profile when a
   lookup is configured, else the post headline) must match the post's company, and
   the address's domain must match that company. Otherwise the job is skipped.
3. **Draft** (O3): the tailored resume to attach first (a configured
   :class:`ResumeSource`: the ATS loop's chosen, parse-checked version for this
   opportunity; no resume, no email), then a tool-less model step over fact-bank items
   only, rejected unless it passes the truthfulness check (QA1). The draft is stored
   before sending so a crash resumes without re-drafting (H3, H9).
4. **Send** (O4): through :class:`~snoozehire.outreach.sender.OutreachSender`, the same
   gate the ``send_email`` tool uses. A sent first email moves the opportunity to
   ``submitted``; the follow-up is due after N days (O5).

The pipeline never lets a model choose the recipient: the address comes from the
engine's own contact finding (S3, ADR-0006).
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from typing import Protocol, runtime_checkable

from snoozehire.collector.linkedin import BudgetedLinkedIn, Pacing, PageSource
from snoozehire.collector.posts import parse_profile_company
from snoozehire.contracts.errors import (
    FabricationDetected,
    InvalidStepOutput,
    InvalidTransition,
    KillSwitchEngaged,
    ModulePaused,
    Parked,
    SnoozeHireError,
)
from snoozehire.contracts.jobs import (
    POST_SUBMIT_STATES,
    ApplyRouteKind,
    LifecycleState,
    Opportunity,
    OpportunityStore,
    ParkInfo,
    ParkReason,
)
from snoozehire.contracts.policy import ModuleName, PolicyService
from snoozehire.contracts.resume import ContactInfo, FactBankProvider, ResumeArtifact
from snoozehire.contracts.tools import SendEmailOutput, SendStatus

from .drafting import OutreachDrafter
from .finder import ContactFinder, FinderOutcome
from .genuineness import check_genuineness
from .models import Contact, MessageStatus, OutreachMessage
from .sender import OutreachSender, SendRequest
from .store import OutreachStore

__all__ = [
    "LinkedInProfileLookup",
    "MemberProfiles",
    "OutreachPipeline",
    "PipelineResult",
    "PipelineStatus",
    "ProfileCompanyLookup",
    "ResumeSource",
]


class PipelineStatus(StrEnum):
    """How one pipeline run for one opportunity ended."""

    SENT = "sent"
    DRY_RUN = "dry_run"
    ALREADY_SENT = "already_sent"
    PARKED = "parked"
    SKIPPED = "skipped"
    REFUSED = "refused"
    FAILED = "failed"
    NOT_READY = "not_ready"


@dataclass(frozen=True, slots=True)
class PipelineResult:
    """The outcome, with the contact and the send result when there was one."""

    status: PipelineStatus
    opportunity_id: str
    detail: str = ""
    contact: Contact | None = None
    send: SendEmailOutput | None = None


@runtime_checkable
class MemberProfiles(Protocol):
    """The member's own contact details for the signature (ON3)."""

    async def contact_info(self, member_id: str) -> ContactInfo | None:
        """Return the member's contact info, or None before setup."""
        ...


@runtime_checkable
class ResumeSource(Protocol):
    """The tailored resume an "email me" message attaches (O3, C10)."""

    async def resume_for(self, member_id: str, opportunity_id: str) -> ResumeArtifact:
        """The opportunity's chosen resume; tailors it first when needed. Raises
        :class:`~snoozehire.contracts.errors.Parked` when none can be made, and another
        :class:`~snoozehire.contracts.errors.SnoozeHireError` to try again later."""
        ...


@runtime_checkable
class ProfileCompanyLookup(Protocol):
    """Looks up a LinkedIn member's current company (O2)."""

    async def current_company(self, member_id: str, profile_url: str) -> str | None:
        """Return the current company on ``profile_url``, or None when unknown."""
        ...


class LinkedInProfileLookup:
    """O2 lookup by reading the poster's profile page through the budgeted LinkedIn
    reader (one LinkedIn action per lookup, S1; warnings pause, S7)."""

    def __init__(
        self,
        pages: PageSource,
        *,
        policy: PolicyService,
        pacing: Pacing | None = None,
        allowed_hosts: tuple[str, ...] = ("linkedin.com",),
    ) -> None:
        self._pages = pages
        self._policy = policy
        self._pacing = pacing
        self._hosts = allowed_hosts

    async def current_company(self, member_id: str, profile_url: str) -> str | None:
        """Read the profile; any refusal or problem gives None (the headline is used)."""
        reader = BudgetedLinkedIn(
            self._pages,
            policy=self._policy,
            member_id=member_id,
            module=ModuleName.COLLECTOR,
            pacing=self._pacing,
            allowed_hosts=self._hosts,
        )
        try:
            snapshot = await reader.fetch(profile_url)
        except (SnoozeHireError, ValueError):
            # Refused, signed out or an account warning (the reader already paused the
            # LinkedIn modules): fall back to the headline shown on the post.
            return None
        return parse_profile_company(snapshot.html)


class OutreachPipeline:
    """Turns one screened "email me" opportunity into a verified, sent email."""

    def __init__(
        self,
        *,
        opportunities: OpportunityStore,
        store: OutreachStore,
        finder: ContactFinder,
        drafter: OutreachDrafter,
        sender: OutreachSender,
        fact_banks: FactBankProvider,
        profiles: MemberProfiles,
        profile_lookup: ProfileCompanyLookup | None = None,
        resumes: ResumeSource | None = None,
    ) -> None:
        self._opportunities = opportunities
        self._store = store
        self._finder = finder
        self._drafter = drafter
        self._sender = sender
        self._fact_banks = fact_banks
        self._profiles = profiles
        self._lookup = profile_lookup
        self._resumes = resumes

    async def run(
        self, member_id: str, opportunity_id: str, *, resume: ResumeArtifact | None = None
    ) -> PipelineResult:
        """Run the pipeline for one opportunity. Never raises for expected outcomes; the
        kill switch and a pause raise (H7). ``resume`` is attached as given; without one,
        the configured :class:`ResumeSource` supplies it."""
        opp = await self._opportunities.get(member_id, opportunity_id)
        if opp is None:
            return PipelineResult(PipelineStatus.NOT_READY, opportunity_id, "no such opportunity")
        not_ready = _readiness(opp)
        if not_ready is not None:
            return PipelineResult(not_ready[0], opportunity_id, not_ready[1])

        contact = await self._contact(member_id, opp)
        if isinstance(contact, PipelineResult):
            return contact
        settings = self._sender.settings
        if not (contact.verified or contact.member_approved):
            status = contact.verification.status.value if contact.verification else "unchecked"
            return await self._park(
                opp,
                ParkReason.UNVERIFIED_CONTACT,
                f"the address {contact.email} is unverified ({status})",
                "Approve the address to send, or skip this job",
                contact,
            )
        if settings.require_genuineness and not (contact.genuine or contact.member_approved):
            reasons = contact.genuineness.reasons if contact.genuineness else []
            return await self._skip(
                opp, "genuineness check failed (O2): " + "; ".join(reasons), contact
            )
        suppression = await self._store.suppression_for(member_id, contact.email)
        if suppression is not None:
            return await self._skip(
                opp, f"the address is suppressed ({suppression.reason})", contact
            )

        if resume is None and self._resumes is not None:
            prepared = await self._resume(self._resumes, member_id, opp, contact)
            if isinstance(prepared, PipelineResult):
                return prepared
            resume, opp = prepared
        draft = await self._draft(member_id, opp, contact, resume)
        if isinstance(draft, PipelineResult):
            return draft
        subject, body = draft
        if opp.state is LifecycleState.SCREENED_ELIGIBLE:
            await self._opportunities.transition(
                member_id,
                opp.id,
                LifecycleState.PREPARED,
                reason="outreach email drafted",
                actor="engine",
            )
        out = await self._sender.send(
            SendRequest(
                member_id=member_id,
                opportunity_id=opp.id,
                contact_id=contact.id,
                subject=subject,
                body=body,
                attachments=[resume.path] if resume else [],
                reason="outreach pipeline",
            )
        )
        return PipelineResult(_status_for(out.status), opp.id, out.detail, contact, out)

    # ------------------------------------------------------------------ steps

    async def _resume(
        self, source: ResumeSource, member_id: str, opp: Opportunity, contact: Contact
    ) -> tuple[ResumeArtifact, Opportunity] | PipelineResult:
        """The tailored resume to attach (O3), and the opportunity as tailoring left it
        (``prepared``). A resume that cannot be made parks the job; a failed model step
        leaves it for the next run."""
        try:
            resume = await source.resume_for(member_id, opp.id)
        except (KillSwitchEngaged, ModulePaused):
            raise
        except Parked as exc:
            info = exc.info
            return await self._park(
                opp,
                info.reason,
                f"no tailored resume to attach: {info.detail or exc.message}",
                info.action or "Tailor the resume or email the poster yourself",
                contact,
            )
        except SnoozeHireError as exc:
            return PipelineResult(
                PipelineStatus.FAILED,
                opp.id,
                f"the tailored resume is not ready: {exc.message[:200]}",
                contact,
            )
        refreshed = await self._opportunities.get(member_id, opp.id)
        return resume, refreshed or opp

    async def _contact(self, member_id: str, opp: Opportunity) -> Contact | PipelineResult:
        extras = opp.posting.extras
        published = [extras["contact_email"]] if extras.get("contact_email") else []
        domains = [extras["company_domain"]] if extras.get("company_domain") else []
        found = await self._finder.find(
            member_id=member_id,
            opportunity_id=opp.id,
            company=opp.posting.company,
            name=extras.get("poster_name", ""),
            published_emails=published,
            company_domains=domains,
        )
        if found.contact is None:
            reason = {
                FinderOutcome.NO_MAIL: "the company domain does not accept mail",
                FinderOutcome.NO_DOMAIN: "no address in the post and no company domain",
            }.get(found.outcome, found.detail or "no verified address found")
            return await self._park(
                opp,
                ParkReason.CONTACT_NOT_FOUND,
                f"contact not found: {reason}",
                "Find the poster's email yourself",
            )
        poster_company = extras.get("poster_company")
        profile_url = extras.get("poster_profile_url")
        if self._lookup is not None and profile_url:
            poster_company = (
                await self._lookup.current_company(member_id, profile_url) or poster_company
            )
        genuineness = check_genuineness(
            post_company=opp.posting.company,
            poster_company=poster_company,
            email=found.contact.email,
        )
        contact = found.contact.model_copy(update={"genuineness": genuineness})
        return await self._store.upsert_contact(contact)

    async def _draft(
        self, member_id: str, opp: Opportunity, contact: Contact, resume: ResumeArtifact | None
    ) -> tuple[str, str] | PipelineResult:
        key = self._sender.key_for(member_id, contact.id, 0)
        existing = await self._store.get_message(member_id, key.value)
        if existing is not None and existing.status in {MessageStatus.DRAFT, MessageStatus.DRY_RUN}:
            return existing.subject, existing.body_text
        fact_bank = await self._fact_banks.latest(member_id)
        me = await self._profiles.contact_info(member_id)
        if fact_bank is None or me is None:
            return PipelineResult(
                PipelineStatus.NOT_READY, opp.id, "the member's fact bank or profile is missing"
            )
        try:
            composed = await self._drafter.draft(
                member_id=member_id,
                opportunity_id=opp.id,
                posting=opp.posting,
                fact_bank=fact_bank,
                sender=me,
                recipient_name=contact.name,
                has_attachment=resume is not None,
            )
        except FabricationDetected as exc:
            detail = "the draft failed the truthfulness check: " + "; ".join(exc.violations[:3])
            return await self._park(
                opp, ParkReason.OTHER, detail, "Write the email yourself", contact
            )
        except InvalidStepOutput as exc:
            return PipelineResult(
                PipelineStatus.FAILED, opp.id, f"draft step failed: {exc.message[:200]}", contact
            )
        await self._store.save_message(
            OutreachMessage(
                member_id=member_id,
                contact_id=contact.id,
                opportunity_id=opp.id,
                campaign=self._sender.settings.campaign,
                sequence=0,
                idempotency_key=key.value,
                message_id=self._sender.message_id_for(key),
                to=contact.email,
                subject=composed.subject,
                body_text=composed.body,
                attachments=[resume.path] if resume else [],
                status=MessageStatus.DRAFT,
                detail="drafted from facts: " + ", ".join(composed.fact_ids),
            )
        )
        return composed.subject, composed.body

    async def _park(
        self,
        opp: Opportunity,
        reason: ParkReason,
        detail: str,
        action: str,
        contact: Contact | None = None,
    ) -> PipelineResult:
        if not opp.is_parked:
            await self._opportunities.park(
                opp.member_id,
                opp.id,
                ParkInfo(reason=reason, detail=detail[:1000], action=action, step="outreach"),
            )
        return PipelineResult(PipelineStatus.PARKED, opp.id, detail, contact)

    async def _skip(self, opp: Opportunity, detail: str, contact: Contact | None) -> PipelineResult:
        try:
            await self._opportunities.transition(
                opp.member_id,
                opp.id,
                LifecycleState.SCREENED_SKIPPED,
                reason=detail[:500],
                actor="engine",
            )
        except InvalidTransition:
            return PipelineResult(PipelineStatus.REFUSED, opp.id, detail, contact)
        return PipelineResult(PipelineStatus.SKIPPED, opp.id, detail, contact)


def _readiness(opp: Opportunity) -> tuple[PipelineStatus, str] | None:
    if opp.posting.apply_route.kind is not ApplyRouteKind.EMAIL:
        return PipelineStatus.SKIPPED, "not an email opportunity"
    if opp.state in POST_SUBMIT_STATES:
        return PipelineStatus.ALREADY_SENT, f"already {opp.state.value}"
    if opp.is_parked:
        return PipelineStatus.NOT_READY, "parked for the member"
    if opp.state not in {LifecycleState.SCREENED_ELIGIBLE, LifecycleState.PREPARED}:
        return PipelineStatus.NOT_READY, f"needs screening first (state {opp.state.value})"
    return None


def _status_for(status: SendStatus) -> PipelineStatus:
    return {
        SendStatus.SENT: PipelineStatus.SENT,
        SendStatus.DRY_RUN: PipelineStatus.DRY_RUN,
        SendStatus.DUPLICATE: PipelineStatus.ALREADY_SENT,
        SendStatus.REFUSED: PipelineStatus.REFUSED,
        SendStatus.FAILED: PipelineStatus.FAILED,
    }[status]
