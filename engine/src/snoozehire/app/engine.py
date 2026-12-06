"""The composition root: one place where every module's real implementation is wired
into the spine (BUILD_BRIEF section 5, ADR-0001, ADR-0003, ADR-0005, ADR-0009).

:func:`build_engine` builds, from a data directory and the members' configs:

* core: the SQL store, audit log and policy service (every side effect goes through it),
  and the H7 auto-pause triggers, fed every apply outcome per adapter (R4);
* resume: file-backed fact banks, profiles and Q&A banks; JD extraction, tailoring,
  the fabrication check, the deterministic ATS scorer, the evaluator, rendering and the
  parse check (the ATS loop parts);
* browser: gated sessions per job in one browser per member, and the tier-1 adapters,
  with the tier-2 model run as the fallback; portal sign-in reads the member's account
  table and vault (BF4, B5), and creates an account only when switched on (B3);
* mail: each member's IMAP/SMTP connector for OTP codes and links;
* spine: the job workflow, the MCP tool registry (every :class:`ToolName` has a
  handler), job tokens and the tool access the Claude Code driver uses;
* the scheduled modules (:class:`~snoozehire.app.modules.EngineModules`): discovery,
  the post collector, the mail monitor, the LinkedIn inbox and outreach, one runner per
  schedule for the runtime (H1).

Everything is constructed synchronously and nothing touches the network until a job
runs, so the console and the CLI can build an engine cheaply. The database schema is
created or migrated with :meth:`Engine.prepare` (``snoozehire store migrate`` in
production).
"""

from __future__ import annotations

import asyncio
import logging
import os
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Protocol, runtime_checkable

from pydantic import BaseModel, ConfigDict, Field

from snoozehire.adapters import default_adapters
from snoozehire.browser.learning import ProposalWriter
from snoozehire.browser.posting import HttpPostingChecker
from snoozehire.browser.proposal_book import ProposalBook
from snoozehire.browser.settings import (
    BrowserSettings,
    handoff_wait_from_env,
    headless_from_env,
    live_from_env,
)
from snoozehire.browser.tools import register_browser_tools
from snoozehire.collector.sql_store import SqlPostStore
from snoozehire.config.paths import DATABASE_FILE, member_dir, sent_log_path
from snoozehire.contracts._base import MemberId, OpportunityId, utc_now
from snoozehire.contracts.adapters import ApplyAdapter
from snoozehire.contracts.config import ConfigProvider, MailConfig, RunMode
from snoozehire.contracts.connectors import MailConnector, Notifier, SecretStore
from snoozehire.contracts.driver import BrainDriver, ProcessRunner, StepResult, StepSpec, StepStatus
from snoozehire.contracts.errors import ConfigError
from snoozehire.contracts.jobs import PortalKind
from snoozehire.contracts.policy import KillSwitchState
from snoozehire.contracts.resume import ContactInfo
from snoozehire.contracts.tools import ToolName
from snoozehire.discovery.sources.jobspy_boards import JobSpyScraper
from snoozehire.driver.claude_code import ClaudeCodeDriver, ClaudeCodeSettings
from snoozehire.inbox.sql_store import SqlInboxStore
from snoozehire.live import LiveBoard
from snoozehire.mail.connector import ImapSmtpConnector
from snoozehire.mail.gates import PolicyOtpGate
from snoozehire.mail.sent_log import JsonlSentLog
from snoozehire.mail.settings import MailServerSettings
from snoozehire.mcp.access import EngineToolAccess
from snoozehire.mcp.handlers import register_spine_tools
from snoozehire.mcp.registry import HandlerRegistry
from snoozehire.mcp.runs import ActiveRuns
from snoozehire.mcp.server import EngineToolServer
from snoozehire.mcp.tokens import JobTokenService
from snoozehire.outreach.sql_store import SqlOutreachStore
from snoozehire.phone.forwarded import ForwardedTextReader, ReadsMailFrom
from snoozehire.phone.messages import DEFAULT_MESSAGES_DB, MacMessagesReader
from snoozehire.phone.source import TextCodes, TextReader
from snoozehire.policy import AutoPause, SqlPolicyService
from snoozehire.profile import FileFactBankProvider, FileProfileStore, FileQaBankStore
from snoozehire.profile import register_tools as register_profile_tools
from snoozehire.profile.slots import SlotResolver
from snoozehire.render import ResumeParseChecker, ResumeRenderer
from snoozehire.scoring import DeterministicAtsScorer
from snoozehire.server.skills import playbook_for as skill_playbook_for
from snoozehire.server.skills import skills_root as find_skills_root
from snoozehire.server.workers import load_workers
from snoozehire.spine.apply import AdapterApplyExecutor, AgentApplyExecutor
from snoozehire.spine.approvals import FileSiteApprovals
from snoozehire.spine.ats_loop import AtsLoopParts
from snoozehire.spine.attempts import FileAttemptLedger
from snoozehire.spine.cooldown import SiteCooldowns
from snoozehire.spine.lessons import FileLessonStore
from snoozehire.spine.provenance import FileProvenanceStore
from snoozehire.spine.services import JobServices
from snoozehire.spine.workflow import JobRunReport, JobWorkflow
from snoozehire.store.audit import SqlAuditSink
from snoozehire.store.db import Database
from snoozehire.store.migrations import upgrade
from snoozehire.store.opportunities import SqlOpportunityStore
from snoozehire.store.runlog import SqlRunLog
from snoozehire.tailoring import (
    LlmEvaluator,
    LlmJdExtractor,
    LlmTailorer,
    MachineFabricationChecker,
)
from snoozehire.vault.accounts import PortalAccountBook

from .accounts import EngineAccounts
from .answers import AnswerProviders
from .linkedin import linkedin_hosts
from .modules import EngineModules, LinkedInPagesFactory
from .outreach import EngineOutreach, MemberSendEmail
from .sessions import BrowserSessionFactory, RunSessionProvider, SessionServices
from .workers import WorkerBrowsers, WorkerDriver

__all__ = ["Engine", "EngineSettings", "MailFactory", "build_engine", "playbook_for"]

_log = logging.getLogger(__name__)


@runtime_checkable
class Cancellable(Protocol):
    """A driver that can kill its running model processes (H7)."""

    async def cancel(self, member_id: str | None = None) -> int:
        """Kill the member's running steps (every member's when None)."""
        ...


class _LateDriver:
    """The engine's driver for a step started by a tool handler registered before the
    driver exists (the answer-slot step, ADR-0012). Fails closed until it is set."""

    def __init__(self) -> None:
        self.driver: BrainDriver | None = None

    async def run(self, spec: StepSpec) -> StepResult:
        """Run ``spec`` with the engine's driver."""
        if self.driver is None:
            return StepResult.failed(StepStatus.ERROR, "no driver yet")
        return await self.driver.run(spec)


type MailFactory = Callable[[MemberId], MailConnector | None]
"""Returns one member's mail connector, or None when mail is not set up."""


def _handoff_wait(env: Mapping[str, str]) -> int:
    wait = handoff_wait_from_env(env)
    return BrowserSettings().handoff_wait_seconds if wait is None else wait


class EngineSettings(BaseModel):
    """Process-level settings of one engine (laptop or team server, ADR-0011)."""

    model_config = ConfigDict(extra="forbid")

    data_dir: Path
    database_url: str | None = Field(
        default=None, description="None: SQLite in the data directory (ADR-0009)."
    )
    mode: RunMode = RunMode.LAPTOP
    browser: BrowserSettings = Field(default_factory=BrowserSettings)
    tool_host: str = "127.0.0.1"
    tool_port: int = Field(default=0, ge=0, le=65535)
    tool_allowed_hosts: list[str] | None = Field(
        default=None,
        description="Host headers the tool server accepts on a non-loopback bind (rebinding).",
    )
    runs_dir: Path | None = Field(
        default=None, description="Per-run Claude Code directories; None: <data_dir>/runs."
    )
    workers_file: Path | None = Field(
        default=None,
        description="Team server: workers.json, how the engine reaches each member's own "
        "worker (Chromium over CDP, run supervisor). None: browser and claude run here.",
    )
    skills_root: Path | None = Field(
        default=None,
        description="Where tier-2 apply runs find the portal playbooks; None: the "
        "bundled or checked-out skills folder (snoozehire.server.skills.skills_root).",
    )
    linkedin_base_url: str = Field(
        default="https://www.linkedin.com",
        description="Where discovery, the collector and the inbox read LinkedIn pages "
        "(the testbed's LinkedIn-like site in tests). Real hosts need browser.live.",
    )

    @classmethod
    def from_env(
        cls, data_dir: Path, *, mode: RunMode, environ: Mapping[str, str] | None = None
    ) -> EngineSettings:
        """Settings for ``data_dir`` plus the variables the server compose file sets
        (``SNOOZEHIRE_MCP_HOST/PORT/ALLOWED_HOSTS``, ``SNOOZEHIRE_RUNS_DIR``,
        ``SNOOZEHIRE_SKILLS_DIR``, ``SNOOZEHIRE_WORKERS_FILE``,
        ``SNOOZEHIRE_BROWSER_LIVE``; ADR-0011)."""
        env = os.environ if environ is None else environ
        hosts = [h for h in env.get("SNOOZEHIRE_MCP_ALLOWED_HOSTS", "").split(",") if h.strip()]
        runs = env.get("SNOOZEHIRE_RUNS_DIR")
        workers = env.get("SNOOZEHIRE_WORKERS_FILE")
        return cls(
            data_dir=data_dir,
            mode=mode,
            browser=BrowserSettings(
                live=live_from_env(env),
                headless=headless_from_env(env),
                handoff_wait_seconds=_handoff_wait(env),
            ),
            tool_host=env.get("SNOOZEHIRE_MCP_HOST", "127.0.0.1"),
            tool_port=int(env.get("SNOOZEHIRE_MCP_PORT", "0") or 0),
            tool_allowed_hosts=[h.strip() for h in hosts] or None,
            runs_dir=Path(runs) if runs else None,
            skills_root=find_skills_root(env),
            workers_file=Path(workers) if workers else None,
        )

    @property
    def members_root(self) -> Path:
        """``<data_dir>/members``: every member's files live in ``<members_root>/<id>``."""
        return self.data_dir / "members"

    @property
    def evidence_root(self) -> Path:
        """``<data_dir>/evidence``: screenshots, saved pages and step traces per member
        and opportunity (BF3); the daily maintenance expires the traces (PV6)."""
        return self.data_dir / "evidence"

    def resolved_skills_root(self) -> Path | None:
        """``skills_root``, else the bundled or checked-out skills folder (None: none)."""
        return self.skills_root or find_skills_root()


def playbook_for(portal: PortalKind, root: Path | None = None) -> str | None:
    """The playbook skill a tier-2 run loads for ``portal``: its own
    (``playbook-<portal>``) when the skills folder has it, else ``playbook-unknown``;
    None when no skills folder is found (the run then goes without a playbook)."""
    base = root if root is not None else find_skills_root()
    return skill_playbook_for(portal, base) if base is not None else None


@dataclass(slots=True)
class Engine:
    """Every wired service of one engine process."""

    settings: EngineSettings
    db: Database
    configs: ConfigProvider
    store: SqlOpportunityStore
    audit: SqlAuditSink
    policy: SqlPolicyService
    auto_pause: AutoPause
    """The H7 auto-pause triggers; apply outcomes are counted per adapter here (R4)."""
    fact_banks: FileFactBankProvider
    profiles: FileProfileStore
    qa_banks: FileQaBankStore
    provenance: FileProvenanceStore
    answers: AnswerProviders
    sessions: BrowserSessionFactory
    runs: ActiveRuns
    tokens: JobTokenService
    registry: HandlerRegistry
    access: EngineToolAccess
    executor: AdapterApplyExecutor
    driver: BrainDriver
    services: JobServices
    workflow: JobWorkflow
    tool_server: EngineToolServer
    mail: MailFactory
    """Each member's mail connector (None when mail is not set up)."""
    accounts: EngineAccounts | None
    """Portal accounts for sign-in and opt-in creation (BF4, B3, B5); None without a
    vault."""
    send_email: MemberSendEmail
    """The ``send_email`` tool handler, on the same senders as :attr:`outreach`."""
    outreach: EngineOutreach
    """First emails, follow-ups and reply handling (O1-O7, BF23)."""
    modules: EngineModules
    """Every scheduled module's runner except apply: discovery, collector, mail monitor
    (outreach replies, job mail, ghosted), LinkedIn inbox and follow-ups (H1)."""

    async def start(self) -> str:
        """Start the MCP tool server tier-2 runs connect to; returns its URL."""
        return await self.tool_server.start()

    async def prepare(self, *, migrate: bool = True) -> None:
        """Create the schema: Alembic migrations (IN4), or ``create_all`` for tests."""
        if migrate:
            await upgrade(self.db)
        else:
            await self.db.create_all()

    async def run_job(
        self, member_id: MemberId, opportunity_id: OpportunityId, *, run_id: str | None = None
    ) -> JobRunReport:
        """Run one job workflow inline (no DBOS); the report never raises for parks."""
        return await self.workflow.run(member_id, opportunity_id, run_id=run_id)

    def tool_names(self) -> frozenset[ToolName]:
        """Every tool with a registered handler."""
        return self.registry.names()

    async def halt_runs(self, member_id: MemberId | None, reason: str) -> int:
        """Stop running model work now (H7): revoke the job tokens of one member (every
        member when None) and kill their running ``claude`` processes. The kill switch
        calls this the moment it is engaged in this process; returns the processes
        killed."""
        if member_id is None:
            revoked = self.tokens.revoke_all()
        else:
            revoked = self.tokens.revoke_member(member_id)
        killed = await self.driver.cancel(member_id) if isinstance(self.driver, Cancellable) else 0
        _log.warning(
            "kill switch for %s (%s): %d token(s) revoked, %d run(s) killed",
            member_id or "everyone",
            reason,
            revoked,
            killed,
        )
        return killed

    async def close(self) -> None:
        """Stop the tool server and the browsers, and dispose of the database engine."""
        try:
            if self.tool_server.running:
                await self.tool_server.stop()
            await self.sessions.close()
        finally:
            await self.db.dispose()


def _default_mail(
    configs: ConfigProvider,
    secrets: SecretStore | None,
    policy: SqlPolicyService,
    members_root: Path,
    data_dir: Path,
) -> MailFactory:
    """Per-member IMAP/SMTP connectors built from each member's ``mail`` config (M1).

    The config is re-read on every call (``FileConfigProvider`` reloads a changed file),
    so a member who finishes the Gmail step, or changes the address or the IMAP/SMTP
    settings, gets a matching connector on the next call, without an engine restart
    ("changes apply on the next run"). While the ``mail`` section is unchanged the same
    connector object is returned, so the outreach sender built on it keeps its send lock
    (O4). "Not set up" is never cached."""
    cache: dict[MemberId, tuple[MailConfig, MailConnector]] = {}

    def factory(member_id: MemberId) -> MailConnector | None:
        config = configs.get(member_id).mail
        cached = cache.get(member_id)
        if cached is not None and cached[0] == config:
            return cached[1]
        if secrets is None or not config.enabled or config.address is None:
            cache.pop(member_id, None)
            return None
        connector = ImapSmtpConnector(
            member_id,
            MailServerSettings.from_config(config),
            secrets,
            PolicyOtpGate(policy),
            sent_log=JsonlSentLog(sent_log_path(data_dir, member_id)),
            member_dir=members_root / member_id,
        )
        cache[member_id] = (config.model_copy(deep=True), connector)
        return connector

    return factory


def _naukri_enabled(configs: ConfigProvider) -> Callable[[MemberId], bool]:
    """Each member's ``naukri.enabled``, read again for every job (off without a config)."""

    def enabled(member_id: MemberId) -> bool:
        try:
            return configs.get(member_id).naukri.enabled
        except ConfigError:
            return False

    return enabled


def _target_cities(configs: ConfigProvider) -> Callable[[MemberId], list[str]]:
    """Each member's searched cities (``locations.cities``), read again for every job;
    none without a config."""

    def cities(member_id: MemberId) -> list[str]:
        try:
            return list(configs.get(member_id).locations.cities)
        except ConfigError:
            return []

    return cities


def _naukri_apply_gap(configs: ConfigProvider) -> Callable[[MemberId], float]:
    """Each member's least seconds between two Naukri Apply clicks (the default without
    a config)."""

    def gap(member_id: MemberId) -> float:
        try:
            return float(configs.get(member_id).caps.naukri_min_seconds_between_applies)
        except ConfigError:
            return 240.0

    return gap


def _default_texts(
    configs: ConfigProvider,
    mail_for: MailFactory,
    *,
    clock: Callable[[], datetime],
    sleeper: Callable[[float], Awaitable[None]],
) -> Callable[[MemberId], TextCodes | None]:
    """Each member's text-message readers from their ``phone_codes`` config (opt-in,
    B4), read again for every session so a change applies to the next job."""

    def factory(member_id: MemberId) -> TextCodes | None:
        try:
            config = configs.get(member_id).phone_codes
        except ConfigError:
            return None
        readers: list[TextReader] = []
        if config.mac_messages:
            path = Path(config.messages_db).expanduser() if config.messages_db else None
            readers.append(MacMessagesReader(path or DEFAULT_MESSAGES_DB))
        if config.forwarded_from is not None and config.forwarded_subject:
            mailbox = mail_for(member_id)
            if isinstance(mailbox, ReadsMailFrom):
                readers.append(
                    ForwardedTextReader(
                        mailbox, sender=str(config.forwarded_from), marker=config.forwarded_subject
                    )
                )
        return TextCodes(readers, clock=clock, sleep=sleeper) if readers else None

    return factory


async def _contact(profiles: FileProfileStore, member_id: MemberId) -> ContactInfo | None:
    """The member's contact details: values a tier-2 run may always enter (QA1, ON3)."""
    profile = await profiles.latest(member_id)
    return profile.contact if profile is not None else None


def build_engine(
    settings: EngineSettings,
    *,
    configs: ConfigProvider,
    driver: BrainDriver | None = None,
    secrets: SecretStore | None = None,
    mail: MailFactory | None = None,
    notifier: Notifier | None = None,
    adapters: Sequence[ApplyAdapter] | None = None,
    db: Database | None = None,
    clock: Callable[[], datetime] = utc_now,
    process_runner: ProcessRunner | None = None,
    sleeper: Callable[[float], Awaitable[None]] = asyncio.sleep,
    linkedin_pages: LinkedInPagesFactory | None = None,
    jobspy_scraper: JobSpyScraper | None = None,
) -> Engine:
    """Wire every module (see the module docstring).

    ``driver`` defaults to the real :class:`ClaudeCodeDriver` (it needs ``secrets`` for
    the member's Claude token); tests pass a ``FakeDriver``, or keep the real driver and
    pass a fake ``process_runner`` in place of the local ``claude`` subprocess. ``mail``
    defaults to connectors built from each member's config and vault. ``db`` shares a
    database the caller already opened (for example the one the vault uses).
    ``sleeper`` waits between outreach sends and verifier checks (O4 spacing) and
    paces LinkedIn and board reads; tests pass one that returns at once.
    ``linkedin_pages`` replaces the member's own browser as the LinkedIn page reader and
    ``jobspy_scraper`` the JobSpy library (tests: fixtures, no network).
    """
    data_dir = settings.data_dir
    members_root = settings.members_root
    # One skills folder for both the playbook choice and the driver's skill copy, so a
    # chosen playbook always exists where the driver looks (tier 2, ADR-0001).
    skills = settings.resolved_skills_root()
    if db is None:
        db = (
            Database.open(settings.database_url)
            if settings.database_url
            else Database.for_sqlite_file(data_dir / DATABASE_FILE)
        )
    audit = SqlAuditSink(db)
    policy = SqlPolicyService(db, configs, audit=audit, notifier=notifier, clock=clock)
    auto_pause = AutoPause(policy, db, configs, clock=clock)
    store = SqlOpportunityStore(db)
    fact_banks = FileFactBankProvider(members_root)
    profiles = FileProfileStore(members_root)
    qa_banks = FileQaBankStore(members_root)
    answers = AnswerProviders(
        profiles=profiles,
        qa_banks=qa_banks,
        fact_banks=fact_banks,
        target_cities=_target_cities(configs),
    )
    provenance = FileProvenanceStore(members_root)
    cooldowns = SiteCooldowns(members_root)
    mail_for = mail or _default_mail(configs, secrets, policy, members_root, data_dir)
    # Team server (TM9): each member's browser and claude runs live in their own worker.
    workers = load_workers(settings.workers_file) if settings.workers_file else None
    # BF4/B5: the per-portal account table (password in the vault) the CLI and console
    # fill, read when a session types a credential; B3 creation when switched on.
    accounts = (
        EngineAccounts(
            PortalAccountBook(db, secrets),
            secrets=secrets,
            policy=policy,
            configs=configs,
            profiles=profiles,
        )
        if secrets is not None
        else None
    )

    # The console's live view: one in-memory board the workflow and every browser
    # session publish to (step and action names only, never values).
    live = LiveBoard(clock=clock)
    sessions = BrowserSessionFactory(
        SessionServices(
            policy=policy,
            store=store,
            evidence_root=settings.evidence_root,
            settings=settings.browser,
            mail=mail_for,
            secrets=secrets,
            accounts=accounts,
            clock=clock,
            browser_for=WorkerBrowsers(settings.browser, workers) if workers is not None else None,
            notifier=notifier,
            texts=_default_texts(configs, mail_for, clock=clock, sleeper=sleeper),
            live=live,
            naukri_apply_gap=_naukri_apply_gap(configs),
            # Sites that showed a check open in the visible browser, also after a restart.
            visible_sites=cooldowns.visible_sites,
        ),
        data_dir=data_dir,
    )

    # MCP tools (ADR-0003): every handler reaches only its own run (TM9).
    runs = ActiveRuns()
    tokens = JobTokenService(clock=clock)
    # H7: every tool call re-reads the kill switch, so an engage in any process stops a
    # running model run's tools at once.
    # T7: the engine serves no more tool calls than a step's turn limit, whatever the
    # model CLI's own limit does.
    registry = HandlerRegistry(
        audit=audit, kill_switch=policy.kill_switch, count_call=runs.count_call
    )
    register_spine_tools(registry, runs)
    register_browser_tools(registry, RunSessionProvider(runs))
    # QA1/S2: every answer lookup_answer gives a run is recorded on it, so the gated
    # session can refuse a value the model typed that no answer gave. A dropdown asked
    # about by its ref gets its options from the run's own last observe (TM9).
    # ADR-0012: a missed question is mapped to one of the member's existing answers, or
    # (a preference only) answered by a cheap tool-less model step and saved for review.
    # The driver is made below, so the step reaches it through a late reference.
    late = _LateDriver()
    # The same steps run before a tier-1 adapter parks a required question.
    answers.resolver = SlotResolver(late.run, answers.save_learned)
    register_profile_tools(
        registry,
        answers.lookup,
        on_answer=runs.record_answer,
        found_on=runs.found_on,
        field_choices=runs.field_choices,
        job_country=runs.job_country,
        job_company=runs.job_company,
        resolver=answers.resolver,
    )
    tool_server = EngineToolServer(
        registry,
        tokens,
        host=settings.tool_host,
        port=settings.tool_port,
        allowed_hosts=settings.tool_allowed_hosts,
    )
    access = EngineToolAccess(tokens, runs, lambda: tool_server.url)

    if driver is None:
        if secrets is None:
            msg = "the Claude Code driver needs the vault (secrets) for the member's token"
            raise ValueError(msg)
        claude = ClaudeCodeSettings(
            runs_root=settings.runs_dir or data_dir / "runs",
            skills_root=skills,
            data_dir=data_dir,  # the playbooks each member accepted (X6)
        )
        if workers is not None and process_runner is None:
            driver = WorkerDriver(claude, secrets, workers, tool_access=access)
        else:
            driver = ClaudeCodeDriver(claude, secrets, tool_access=access, runner=process_runner)
    late.driver = driver

    agent = AgentApplyExecutor(
        access,
        sessions,
        playbook_for=lambda portal: playbook_for(portal, skills),
        # X6/B2: proposals from tier-2 runs, for review only (never applied, S3).
        proposals=lambda member_id: ProposalWriter(
            member_dir(data_dir, member_id) / "proposals", clock=clock
        ),
        contact_for=lambda member_id: _contact(profiles, member_id),
        # Self-learning: each tier-2 run's review keeps lessons for the next run on the
        # same site (hints only, versioned; spine/lessons.py).
        lessons=FileLessonStore(members_root),
        # X6: a playbook the member accepted in the console loads on that site's runs.
        site_playbook=ProposalBook(data_dir).installed_playbook,
        # R1/BF2: page calls are bracketed in the attempt record, so an interrupted
        # attempt that sent nothing is applied again instead of parked for a re-check.
        attempts=FileAttemptLedger(members_root),
    )
    # One approvals store for the workflow and the executor (a job moved off LinkedIn
    # uses the new site's approvals on its first run).
    approvals = FileSiteApprovals(members_root)
    executor = AdapterApplyExecutor(
        list(adapters) if adapters is not None else default_adapters(_naukri_enabled(configs)),
        sessions,
        answers.for_apply,
        policy,
        fallback=agent,
        approvals=approvals,
        attempts=FileAttemptLedger(members_root),
    )
    services = JobServices(
        store=store,
        policy=policy,
        config=configs,
        fact_banks=fact_banks,
        profiles=profiles,
        jd_extractor=LlmJdExtractor(),
        ats=AtsLoopParts(
            tailorer=LlmTailorer(),
            checker=MachineFabricationChecker(),
            scorer=DeterministicAtsScorer(),
            renderer=ResumeRenderer(),
            evaluator=LlmEvaluator(),
            parse_checker=ResumeParseChecker(),
        ),
        apply=executor,
        provenance=provenance,
        driver=driver,
        data_root=members_root,
        approvals=approvals,
        live=live,
        # A job that waited on a question the member's answers now give runs again.
        answers=answers.for_member,
        # A site that showed a CAPTCHA rests, then is retried slower (never solved).
        cooldowns=cooldowns,
        audit=audit,
        notifier=notifier,
        clock=clock,
        adapter_health=auto_pause,
        # BF1: one plain GET of the posting page before tailoring and the browser; real
        # hosts only with browser.live on, and never a LinkedIn page (S1).
        posting_check=HttpPostingChecker(
            live=settings.browser.live, linkedin_hosts=settings.browser.linkedin_hosts
        ),
        # H5/T4: every scheduled run and each job of it is reported in run_logs.
        run_log=SqlRunLog(db),
    )
    workflow = JobWorkflow(services)

    # Outreach (O1-O7): durable contacts, sent log and suppressions, so opt-outs and
    # bounces survive a restart and the policy layer checks the same rows (O6, S6, R1).
    outreach = EngineOutreach(
        db=db,
        policy=policy,
        opportunities=store,
        configs=configs,
        mail=mail_for,
        fact_banks=fact_banks,
        profiles=profiles,
        outreach=SqlOutreachStore(db),
        driver=driver,
        data_dir=data_dir,
        audit=audit,
        notifier=notifier,
        clock=clock,
        sleeper=sleeper,
        # O3: an "email me" message attaches the ATS loop's tailored resume.
        workflow=workflow,
    )
    send_email = MemberSendEmail(outreach, fact_banks=fact_banks, profiles=profiles)
    registry.register(ToolName.SEND_EMAIL, send_email)
    modules = EngineModules(
        db=db,
        policy=policy,
        store=store,
        configs=configs,
        mail=mail_for,
        fact_banks=fact_banks,
        profiles=profiles,
        driver=driver,
        outreach=outreach,
        sessions=sessions,
        posts=SqlPostStore(db),
        inbox=SqlInboxStore(db),
        linkedin_base_url=settings.linkedin_base_url,
        linkedin_hosts=linkedin_hosts(settings.linkedin_base_url, settings.browser.linkedin_hosts),
        notifier=notifier,
        clock=clock,
        sleeper=sleeper,
        linkedin_pages=linkedin_pages,
        jobspy_scraper=jobspy_scraper,
        live=live,
    )

    engine = Engine(
        settings=settings,
        db=db,
        configs=configs,
        store=store,
        audit=audit,
        policy=policy,
        auto_pause=auto_pause,
        fact_banks=fact_banks,
        profiles=profiles,
        qa_banks=qa_banks,
        provenance=provenance,
        answers=answers,
        sessions=sessions,
        runs=runs,
        tokens=tokens,
        registry=registry,
        access=access,
        executor=executor,
        driver=driver,
        services=services,
        workflow=workflow,
        tool_server=tool_server,
        mail=mail_for,
        accounts=accounts,
        send_email=send_email,
        outreach=outreach,
        modules=modules,
    )

    async def on_kill(state: KillSwitchState) -> None:
        await engine.halt_runs(state.member_id, state.reason)

    # H7: engaging the switch (console, WhatsApp, the runtime) stops running work now.
    policy.kill_switch.add_listener(on_kill)
    return engine
