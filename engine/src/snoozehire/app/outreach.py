"""The ``send_email`` tool for every member (O3, O4, R1, S6, ADR-0006).

The outreach module's :class:`SendEmailTool` wraps one member's
:class:`OutreachSender`. :class:`MemberSendEmail` builds that sender per member, from
the member's config and mailbox, and refuses when mail is not set up. Every send still
goes through the policy layer inside the sender (allowlist, caps, suppression,
deterministic Message-ID, idempotency key).
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime
from pathlib import Path

from snoozehire.config.paths import member_dir
from snoozehire.contracts._base import MemberId, utc_now
from snoozehire.contracts.config import ConfigProvider
from snoozehire.contracts.connectors import MailConnector
from snoozehire.contracts.jobs import OpportunityStore
from snoozehire.contracts.policy import AuditSink, PolicyService
from snoozehire.contracts.resume import ContactInfo, FactBankProvider, ProfileSource
from snoozehire.contracts.tools import SendEmailInput, SendEmailOutput, SendStatus, ToolContext
from snoozehire.outreach.sender import OutreachSender
from snoozehire.outreach.settings import OutreachSettings
from snoozehire.outreach.store import InMemoryOutreachStore, OutreachStore
from snoozehire.outreach.tool import SendEmailTool

__all__ = ["MemberSendEmail"]


class MemberSendEmail:
    """``ToolHandler[SendEmailInput, SendEmailOutput]`` dispatching to the caller's own
    member (TM2): the token's member decides the mailbox, never the tool input."""

    def __init__(
        self,
        *,
        policy: PolicyService,
        store: OpportunityStore,
        configs: ConfigProvider,
        mail: Callable[[MemberId], MailConnector | None],
        fact_banks: FactBankProvider,
        profiles: ProfileSource,
        data_dir: Path,
        audit: AuditSink | None = None,
        outreach: OutreachStore | None = None,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self._policy = policy
        self._store = store
        self._configs = configs
        self._mail = mail
        self._fact_banks = fact_banks
        self._profiles = profiles
        self._data_dir = data_dir
        self._audit = audit
        # lean-ctx: in-memory contacts/messages until core ships the OutreachStore tables
        # (deferred change request); R1 still holds through the policy key + sent log.
        self._outreach: OutreachStore = outreach or InMemoryOutreachStore()
        self._clock = clock
        self._tools: dict[MemberId, SendEmailTool | None] = {}

    @property
    def outreach_store(self) -> OutreachStore:
        """The contacts and sent messages behind the tool (pruned for PV3)."""
        return self._outreach

    async def _contact(self, member_id: str) -> ContactInfo | None:
        profile = await self._profiles.latest(member_id)
        return profile.contact if profile is not None else None

    def _tool(self, member_id: MemberId) -> SendEmailTool | None:
        if member_id in self._tools:
            return self._tools[member_id]
        tool: SendEmailTool | None = None
        connector = self._mail(member_id)
        if connector is not None:
            try:
                settings = OutreachSettings.from_config(
                    self._configs.get(member_id), lock_dir=member_dir(self._data_dir, member_id)
                )
            except ValueError:
                settings = None
            if settings is not None:
                sender = OutreachSender(
                    policy=self._policy,
                    store=self._outreach,
                    mail=connector,
                    settings=settings,
                    opportunities=self._store,
                    audit=self._audit,
                    clock=self._clock or utc_now,
                )
                tool = SendEmailTool(
                    sender, fact_banks=self._fact_banks, member_contact=self._contact
                )
        self._tools[member_id] = tool
        return tool

    async def __call__(self, ctx: ToolContext, args: SendEmailInput, /) -> SendEmailOutput:
        """Send for the token's member only, or refuse when mail is not set up."""
        tool = self._tool(ctx.claims.member_id)
        if tool is None:
            return SendEmailOutput(
                status=SendStatus.REFUSED, detail="mail is not set up for this member"
            )
        return await tool(ctx, args)
