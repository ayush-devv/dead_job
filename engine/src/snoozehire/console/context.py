"""The console's dependencies and per-app context (wired at integration, ADR-0008)."""

from __future__ import annotations

from collections.abc import Callable
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass
from typing import cast

from fastapi import Request
from fastapi.templating import Jinja2Templates

from snoozehire.browser.proposal_book import ProposalBook
from snoozehire.contracts.connectors import SecretStore, SheetSync
from snoozehire.contracts.jobs import OpportunityStore
from snoozehire.contracts.policy import AuditSink, PolicyService
from snoozehire.contracts.resume import FactBankProvider, ProfileProvider
from snoozehire.live import LiveBoard
from snoozehire.notify.dispatcher import NotificationDispatcher
from snoozehire.notify.log import NotificationLog
from snoozehire.notify.whatsapp_webhook import WhatsAppWebhook
from snoozehire.outreach.store import OutreachStore

from .ports import (
    BudgetReader,
    ConfigStore,
    HealthProbe,
    MailCounts,
    MemberDirectory,
    PortalAccounts,
    ResumeImporter,
    RunController,
    RunReports,
    SignInLauncher,
    SiteApprovalBook,
    WaitingAnswers,
)
from .ratelimit import SlidingWindowLimiter
from .settings import ConsoleSettings

__all__ = ["ConsoleContext", "ConsoleDeps", "get_console"]


@dataclass(frozen=True, slots=True, kw_only=True)
class ConsoleDeps:
    """Everything the console calls. Contract protocols where they exist (store, policy,
    audit, vault, profiles, fact banks, sheet sync), console ports otherwise
    (:mod:`.ports`)."""

    store: OpportunityStore
    policy: PolicyService
    audit: AuditSink
    secrets: SecretStore
    members: MemberDirectory
    configs: ConfigStore
    runner: RunController
    resumes: ResumeImporter
    health: HealthProbe
    notifications: NotificationLog
    dispatcher: NotificationDispatcher | None = None
    policy_notifies: bool = False
    """True when the policy service itself sends the pause and kill-switch alerts through
    :attr:`dispatcher` (the composition root wires it), so the run controls do not send
    a second one (E6, H7)."""
    profiles: ProfileProvider | None = None
    """The member's versioned profile: contact, work authorization per country and
    standing answers, edited on the setup wizard's profile step (ON3, ON4, ON11)."""
    fact_banks: FactBankProvider | None = None
    """The versioned fact bank, for the years per skill on the profile step (ON9)."""
    sign_in: SignInLauncher | None = None
    accounts: PortalAccounts | None = None
    """The member's portal accounts for sign-in (BF4, B5), edited on the settings page;
    None hides the section."""
    sheet_sync: SheetSync | None = None
    runs: RunReports | None = None
    """Recent run reports for the run controls page (H5, T4); None hides the section."""
    site_approvals: SiteApprovalBook | None = None
    """Sites the member allowed per employer (approve once, ADR-0005): the "Allow and
    continue" action in Needs attention and the list on the settings page; None hides both."""
    waiting: WaitingAnswers | None = None
    """Questions skipped after an application went out (Naukri), for Needs attention;
    None hides them."""
    outreach: OutreachStore | None = None
    """The member's outreach drafts and sent log, for the read-only outreach page (O3,
    O4); None shows the page empty."""
    whatsapp_webhook: WhatsAppWebhook | None = None
    live: LiveBoard | None = None
    """What the engine is doing right now (in memory), for the live view; None: the
    view shows the job states only."""
    budgets: BudgetReader | None = None
    """Budget counters with limits, for the live view's AI turns per job; None hides them."""
    mail_counts: MailCounts | None = None
    """Today's mail by category, for the live view's mailbox; None hides the counts."""
    proposals: ProposalBook | None = None
    """The member's learned proposals (X6) for the proposals page; None shows it empty."""
    lifespan: Callable[[], AbstractAsyncContextManager[None]] | None = None
    """Runs for the app's lifetime: the composition root starts the engine's tool
    server, the durable spine and the schedules here (ADR-0011)."""


@dataclass(frozen=True, slots=True)
class ConsoleContext:
    """Per-app state stored on ``app.state.console``."""

    deps: ConsoleDeps
    settings: ConsoleSettings
    templates: Jinja2Templates
    login_limiter: SlidingWindowLimiter
    htmx: bool


def get_console(request: Request) -> ConsoleContext:
    """The :class:`ConsoleContext` of the app serving ``request``."""
    return cast("ConsoleContext", request.app.state.console)
