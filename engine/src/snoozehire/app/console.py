"""Console <-> engine wiring (BUILD_BRIEF section 5, ADR-0008, H8, H9, ON1, ON7, TM5).

:func:`build_console_deps` is the factory ``snoozehire console serve`` uses (registered
by :func:`install`; :mod:`snoozehire.console.wiring` falls back to it). It builds the
console's ports on the real engine: the SQL store, policy, audit log and vault, plus

* :class:`FileMemberDirectory`: members in ``<data_dir>/members.json`` (TM6);
* :class:`FileConfigStore`: each member's validated YAML config (G1, G2);
* :class:`EngineRunController`: "run now" runs any module through the spine's ticker
  (kill switch, pause and run window checked again) and queues apply jobs on the
  durable spine (inline when the runtime is not running); "resume parked" saves a
  ``needs_answer`` answer to the Q&A bank, then hands the job back; a failed
  background run is logged, audited and alerted;
* :class:`EngineResumeImporter`: resume upload -> fact bank, read by script + AI on
  the member's metered driver; the AI's facts wait for the member to confirm them
  (ON1, ON2, T7);
* :class:`EngineHealthProbe`: store, mailbox and Claude token checks (ON7);
* the notification dispatcher (E6, H7): the durable console log
  (:class:`~snoozehire.notify.sql_log.SqlNotificationLog`), the ``email`` channel to the
  member's own address (:func:`email_channel`, with the daily digest sent by the
  runtime's maintenance timer) and, when the admin set it up, the ``whatsapp`` channel
  (:mod:`snoozehire.app.notifications`). The engine's own alerts (pauses, the kill
  switch, parked jobs, mail and LinkedIn alerts, failed console runs) reach it through
  :class:`DispatchRelay`, so a member with only email learns about an auto-pause;
* the one-way Google Sheets sync (E7), behind "Sync now" and pushed every hour by the
  runtime's maintenance timer for members who enabled it, and the WhatsApp webhook,
  which ``console serve --server`` serves on its own port for Tailscale Funnel;
* the profile and fact-bank stores, so the setup wizard's profile step records work
  authorization per country and the standing answers the screener and the answer
  provider read (ON3, ON4, ON11, BF13).

On a laptop the console brings the schema up to date when it starts (Alembic, with a
backup first when the database already holds data, IN4): nothing else in the laptop
setup migrates, and a fresh install has no tables. A team server migrates explicitly
(``server install`` / ``server update`` run ``snoozehire store migrate``).
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import uuid
from collections.abc import AsyncGenerator, Coroutine, Mapping, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from pathlib import Path, PurePath
from typing import cast

import yaml
from filelock import FileLock
from sqlalchemy import text

from snoozehire.adapters.base import needs_answer_question
from snoozehire.browser.cookies import (
    LINKEDIN_SESSION_COOKIE,
    NAUKRI_SESSION_COOKIE,
    has_live_cookie,
)
from snoozehire.browser.proposal_book import ProposalBook
from snoozehire.browser.runtime import default_profile_dir
from snoozehire.browser.settings import BrowserMode
from snoozehire.config import FileConfigProvider
from snoozehire.config.paths import DATABASE_FILE, kek_path, member_dir
from snoozehire.console.context import ConsoleDeps
from snoozehire.console.ports import ProposedFact, ResumeImportSummary, RunRefused
from snoozehire.console.settings import ConsoleSettings
from snoozehire.console.wiring import default_data_dir
from snoozehire.contracts._base import MemberId, OpportunityId, utc_now
from snoozehire.contracts.config import (
    MemberInfo,
    MemberRole,
    RunMode,
    ServerConfig,
    SnoozeHireConfig,
)
from snoozehire.contracts.connectors import (
    ConnectorHealth,
    MailConnector,
    Notification,
    NotificationKind,
    Notifier,
    NotifyResult,
    Priority,
    SecretStore,
    is_reserved_member_id,
)
from snoozehire.contracts.driver import BrainDriver
from snoozehire.contracts.errors import ConfigError
from snoozehire.contracts.jobs import LifecycleState, ParkReason
from snoozehire.contracts.policy import AuditEvent, ModuleName
from snoozehire.contracts.resume import FactBank, FactBankItem, FactKind, ImportFormat, Profile
from snoozehire.driver.claude_code import ClaudeCodeDriver
from snoozehire.notify.dispatcher import NotificationDispatcher
from snoozehire.notify.email_digest import EmailNotifier, InMemoryDigestQueue
from snoozehire.notify.sql_log import SqlNotificationLog
from snoozehire.outreach.sql_store import SqlOutreachStore
from snoozehire.profile.ai_import import AiProposal, RejectedFact, add_ai_facts
from snoozehire.profile.importer import ImportResult
from snoozehire.profile.readers import SourceLine
from snoozehire.server.keepawake import KeepAwakeController
from snoozehire.spine.revive import revive_answerable
from snoozehire.spine.runtime import (
    MODULE_FOR,
    JobTicket,
    ScheduledModule,
    Ticker,
    held_portals,
    one_per_held_portal,
    run_id_for,
)
from snoozehire.spine.self_heal import heal_parked
from snoozehire.spine.workflow import JobRunStatus
from snoozehire.store.db import Database
from snoozehire.store.runlog import SqlRunLog
from snoozehire.vault import open_secret_store

from .answers import FileWaitingAnswers
from .engine import Engine, EngineSettings, build_engine
from .modules import SqlMailCounts
from .notifications import (
    DigestSender,
    SheetSyncer,
    build_whatsapp,
    load_whatsapp_settings,
    sheet_sync,
)
from .resume_import import read_resume
from .resume_import import read_with_ai as read_resume_with_ai
from .runtime import EngineRuntime
from .sign_in import LocalSignInLauncher
from .workers import WorkerDriver

__all__ = [
    "ConsoleEngine",
    "DispatchRelay",
    "EngineHealthProbe",
    "EngineResumeImporter",
    "EngineRunController",
    "FileConfigStore",
    "FileMemberDirectory",
    "build_console",
    "build_console_deps",
    "email_channel",
    "install",
    "open_database",
    "server_members",
]

_log = logging.getLogger(__name__)

_APPLY_STATES = (LifecycleState.SCREENED_ELIGIBLE, LifecycleState.PREPARED)
_SUFFIX = {
    ImportFormat.PDF: ".pdf",
    ImportFormat.DOCX: ".docx",
    ImportFormat.LATEX: ".tex",
    ImportFormat.MARKDOWN: ".md",
    ImportFormat.TEXT: ".txt",
}


class FileMemberDirectory:
    """Members in one JSON file, written atomically under a file lock (TM6)."""

    def __init__(
        self,
        path: Path,
        *,
        seed: MemberInfo | None = None,
        authoritative: Sequence[MemberInfo] = (),
    ) -> None:
        """``seed`` is written only into a new file (the laptop's single member);
        ``authoritative`` members (deploy's ``server.yaml``, written by ``snoozehire
        server member add``) replace the stored entries with the same ID every start."""
        self._path = path
        self._lock = FileLock(str(path) + ".lock")
        with self._lock:
            members = self._read()
            if seed is not None and not path.exists():
                members[seed.id] = seed
            for member in authoritative:
                members[member.id] = member
            if members or seed is not None:
                self._write(members)

    def _read(self) -> dict[str, MemberInfo]:
        if not self._path.exists():
            return {}
        raw: object = json.loads(self._path.read_text("utf-8"))
        items = cast("list[object]", raw) if isinstance(raw, list) else []
        members = [MemberInfo.model_validate(item) for item in items]
        return {m.id: m for m in members}

    def _write(self, members: Mapping[str, MemberInfo]) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self._path.with_suffix(".tmp")
        data = [m.model_dump(mode="json") for m in sorted(members.values(), key=lambda m: m.id)]
        tmp.write_text(json.dumps(data, indent=2), "utf-8")
        tmp.replace(self._path)

    async def list_members(self) -> list[MemberInfo]:
        """Every member sorted by ID."""
        with self._lock:
            return sorted(self._read().values(), key=lambda m: m.id)

    async def get(self, member_id: MemberId) -> MemberInfo | None:
        """One member, or None."""
        with self._lock:
            return self._read().get(member_id)

    async def by_login(self, login: str) -> MemberInfo | None:
        """The active member whose Tailscale login is ``login`` (TM5)."""
        wanted = login.strip().lower()
        for member in await self.list_members():
            if member.active and (member.tailscale_login or "").lower() == wanted:
                return member
        return None

    async def save(self, member: MemberInfo) -> MemberInfo:
        """Add or update a member; reserved engine IDs are refused (TM9)."""
        if is_reserved_member_id(member.id):
            msg = f"{member.id!r} is reserved by the engine"
            raise ValueError(msg)
        with self._lock:
            members = self._read()
            members[member.id] = member
            self._write(members)
        return member


class DispatchRelay:
    """The engine's :class:`Notifier` (policy pauses, the kill switch, parked jobs),
    forwarding to the console's dispatcher once it exists: the dispatcher needs the
    engine's kill switch, so it is built after the engine (E6, H7)."""

    def __init__(self) -> None:
        self.target: NotificationDispatcher | None = None

    @property
    def name(self) -> str:
        """Channel name."""
        return "dispatcher"

    async def notify(self, notification: Notification) -> NotifyResult:
        """Fan ``notification`` out to the console and every channel; returns the console
        result (the other results are audited by the dispatcher)."""
        if self.target is None:
            return NotifyResult(channel=self.name, delivered=False, detail="not_wired")
        results = await self.target.notify(notification)
        return results[0]


def email_channel(engine: Engine, configs: FileConfigStore) -> EmailNotifier:
    """The ``email`` channel on the engine's policy service and each member's own mail
    connector (ADR-0006, ADR-0008): safety alerts, offers, interviews and assessments to
    the member's own address."""

    async def mail_for(member_id: MemberId) -> MailConnector:
        connector = engine.mail(member_id)
        if connector is None:
            msg = "mail is not set up for this member"
            raise ConfigError(msg)
        return connector

    return EmailNotifier(
        configs=configs, mail_for=mail_for, policy=engine.policy, queue=InMemoryDigestQueue()
    )


class FileConfigStore:
    """The console's writable config store over :class:`FileConfigProvider` (G2)."""

    def __init__(self, provider: FileConfigProvider) -> None:
        self._provider = provider

    async def load(self, member_id: MemberId) -> SnoozeHireConfig | None:
        """The member's saved config, or None before the setup wizard saved one."""
        if not self._provider.path_for(member_id).exists():
            return None
        return self._provider.get(member_id)

    async def save(self, config: SnoozeHireConfig) -> None:
        """Validate (already done by the model) and write atomically."""
        self._provider.save(config)


_RUN_ORDER: tuple[ScheduledModule, ...] = (
    ScheduledModule.DISCOVERY,
    ScheduledModule.COLLECTOR,
    ScheduledModule.MAIL_MONITOR,
    ScheduledModule.LINKEDIN_INBOX,
    ScheduledModule.FOLLOW_UPS,
    ScheduledModule.APPLY,
)
"""What "run everything now" runs, in order: find jobs first, apply last (H8)."""

_SCHEDULE_FOR: dict[ModuleName, ScheduledModule] = {
    module: scheduled
    for scheduled, module in MODULE_FOR.items()
    # The fresh-jobs run also belongs to discovery (one pause stops both), but "run
    # discovery now" is the full search. The morning to-do pauses with the monitor, but
    # "run the monitor now" reads mail.
    if scheduled not in {ScheduledModule.FRESH_JOBS, ScheduledModule.HUMAN_TODO}
}


async def _no_submit(
    member_id: MemberId, opportunity_id: OpportunityId, *, run_id: str | None = None
) -> JobTicket:
    del member_id, opportunity_id, run_id
    msg = "apply jobs are run by the controller, not the ticker"
    raise RuntimeError(msg)


class EngineRunController:
    """ "Run now" and "resume parked" (H8, H9).

    * Every module runs through the spine's ticker, so the kill switch, the module's
      pause and the run window are checked again (H7, H10); a module that cannot run
      now is refused with :class:`~snoozehire.console.ports.RunRefused`.
    * Apply jobs are queued on the durable spine while the runtime runs (``console
      serve``), else run inline in this process.
    * Resuming a ``needs_answer`` park first saves the member's answer to their Q&A
      bank under the parked question (ON8, BF11), so the next run fills it in. On the
      durable spine the job is queued before this returns, so a failed hand-off raises
      and the console parks the job again.
    * A background run that fails is logged, audited and raised as a console alert;
      :meth:`drain` returns those failures."""

    def __init__(
        self,
        engine: Engine,
        runtime: EngineRuntime | None = None,
        *,
        notifier: Notifier | None = None,
    ) -> None:
        self._engine = engine
        self._runtime = runtime
        self._notifier = notifier
        self._tasks: set[asyncio.Task[object]] = set()
        self._failures: list[BaseException] = []
        self._ticker = (
            runtime.spine.ticker
            if runtime is not None
            # Jobs a search selects come back to this controller (defer_submit), which
            # runs them like every other job: queued on the spine, or inline.
            else Ticker(engine.services, _no_submit, engine.modules.runners(), defer_submit=True)
        )

    # ------------------------------------------------------------------ background runs

    def _spawn(
        self, coro: Coroutine[object, object, object], *, member_id: MemberId, what: str
    ) -> None:
        task = asyncio.ensure_future(coro)
        self._tasks.add(task)
        task.add_done_callback(lambda done: self._finished(done, member_id, what))

    def _finished(self, task: asyncio.Task[object], member_id: MemberId, what: str) -> None:
        self._tasks.discard(task)
        if task.cancelled():
            return
        exc = task.exception()
        if exc is None:
            return
        self._failures.append(exc)
        _log.error("%s for %s failed", what, member_id, exc_info=exc)
        report = asyncio.ensure_future(self._report_failure(member_id, what, exc))
        self._tasks.add(report)
        report.add_done_callback(self._tasks.discard)

    async def _report_failure(self, member_id: MemberId, what: str, exc: BaseException) -> None:
        """Audit the failure and tell the member (console first, E6). Only the error
        type is recorded: an exception message can carry page text (SEC1)."""
        error = type(exc).__name__
        try:
            await self._engine.audit.record(
                AuditEvent(
                    member_id=member_id,
                    actor="engine",
                    action="console.run.failed",
                    target=what,
                    outcome="failed",
                    reason=error,
                )
            )
            if self._notifier is not None:
                await self._notifier.notify(
                    Notification(
                        member_id=member_id,
                        kind=NotificationKind.OTHER,
                        priority=Priority.HIGH,
                        title=f"{what.capitalize()} failed"[:200],
                        body=f"The run stopped with an error ({error}). Nothing was "
                        "retried; the engine log has the details.",
                    )
                )
        except Exception:
            _log.exception("could not report the failed %s for %s", what, member_id)

    async def drain(self) -> list[BaseException]:
        """Wait for every background run (tests, shutdown); returns the failures since
        the last drain (each one was already logged, audited and alerted)."""
        while self._tasks:
            await asyncio.gather(*list(self._tasks), return_exceptions=True)
        failures, self._failures = self._failures, []
        return failures

    # ------------------------------------------------------------------ runs

    @property
    def durable(self) -> bool:
        """True when jobs go to the DBOS spine (H3)."""
        return self._runtime is not None and self._runtime.running

    async def _ensure_tools(self) -> None:
        if not self._engine.tool_server.running:
            await self._engine.start()  # tier-2 runs need the tool server

    async def _run_one(
        self, member_id: MemberId, opportunity_id: OpportunityId, run_id: str | None = None
    ) -> bool:
        """Queue or run one job; False when the run stopped (kill switch, pause).
        ``run_id`` reports the job on that run (H5, T4)."""
        if self._runtime is not None and self._runtime.running:
            await self._runtime.submit(member_id, opportunity_id, run_id=run_id)
            return True
        await self._ensure_tools()
        report = await self._engine.run_job(member_id, opportunity_id, run_id=run_id)
        return report.status is not JobRunStatus.STOPPED

    async def _apply_all(self, member_id: MemberId, run_id: str) -> bool:
        store = self._engine.store
        await revive_answerable(self._engine.services, member_id)  # answerable by now
        await heal_parked(self._engine.services, member_id)  # dead postings, engine faults
        due = await store.list_for_member(member_id, states=_APPLY_STATES, parked=False)
        # Run now skips the cap and pacing, but never a held portal (R4).
        due = one_per_held_portal(due, await held_portals(self._engine.services))
        await self._ticker.log_open(member_id, run_id, ScheduledModule.APPLY, jobs=len(due))
        for opp in due:
            if not await self._run_one(member_id, opp.id, run_id):
                await self._ticker.log_close(member_id, run_id, "stopped", {})
                return False
        return True

    async def _run_modules(
        self, member_id: MemberId, modules: Sequence[ScheduledModule], run_id: str
    ) -> None:
        for module in modules:
            if module is ScheduledModule.APPLY:
                if not await self._apply_all(member_id, f"{run_id}:apply"):
                    return
                continue
            at = self._engine.services.clock()
            report = await self._ticker.tick(member_id, module, at)
            _log.info("%s: %s %s %s", run_id, module.value, report.status, report.detail)
            if report.status == "stopped":
                return
            # A search that found eligible jobs selected them for applying right away
            # (newest first, within the cap); its apply run row is already open.
            apply_run = run_id_for(member_id, ScheduledModule.APPLY, at)
            for opportunity_id in report.apply_due:
                if not await self._run_one(member_id, opportunity_id, apply_run):
                    return

    async def run_now(self, member_id: MemberId, module: ModuleName | None) -> str:
        """Run ``module`` now (None: every module, discovery first and apply last).

        Raises :class:`~snoozehire.console.ports.RunRefused` when nothing can run now:
        the kill switch, a pause or the run window blocks it, or no runner exists."""
        wanted = _RUN_ORDER if module is None else (_SCHEDULE_FOR[module],)
        runnable = self._ticker.modules()
        allowed: list[ScheduledModule] = []
        refused: list[str] = []
        for scheduled in wanted:
            if scheduled not in runnable:
                refused.append(f"{scheduled.value}: not available on this engine")
                continue
            blocked = await self._ticker.check(member_id, scheduled)
            if blocked is not None:
                refused.append(f"{scheduled.value}: {blocked.detail}")
                continue
            allowed.append(scheduled)
        if not allowed:
            raise RunRefused("; ".join(refused))
        run_id = f"run-{uuid.uuid4().hex[:12]}"
        names = ", ".join(m.value for m in allowed)
        self._spawn(
            self._run_modules(member_id, allowed, run_id),
            member_id=member_id,
            what=f"run now ({names})",
        )
        return run_id

    # ------------------------------------------------------------------ resume (H9)

    async def _save_answer(self, member_id: MemberId, question: str, answer: str) -> None:
        """Save the member's answer for ``question`` (ON8). It replaces a saved answer
        for the same question: the member just answered this very question (BF10)."""

        def save() -> None:
            bank = self._engine.qa_banks.load(member_id)
            bank.add(question, answer, overwrite=True)
            self._engine.qa_banks.save(bank)

        await asyncio.to_thread(save)

    async def resume_parked(
        self,
        member_id: MemberId,
        opportunity_id: OpportunityId,
        *,
        step: str | None,
        inputs: Mapping[str, str],
    ) -> None:
        """Continue the resolved job; the workflow skips finished steps (H9).

        ``inputs`` may carry ``answer`` with the park's ``reason`` and ``detail``: for a
        ``needs_answer`` park the answer is saved first. Raises when the job could not
        be handed over (the console then parks it again)."""
        del step  # the workflow re-plans from the stored state
        answer = inputs.get("answer", "").strip()
        if answer and inputs.get("reason") == ParkReason.NEEDS_ANSWER.value:
            question = needs_answer_question(inputs.get("detail", ""))
            if question is None:
                msg = "the parked job does not say which question to answer"
                raise ValueError(msg)
            await self._save_answer(member_id, question, answer)
        if self.durable:
            assert self._runtime is not None  # noqa: S101 - durable implies a runtime
            await self._runtime.submit(member_id, opportunity_id)
            return
        await self._ensure_tools()
        self._spawn(
            self._run_one(member_id, opportunity_id), member_id=member_id, what="resumed job"
        )


def _shown(fact: FactBankItem) -> ProposedFact:
    return ProposedFact(
        id=fact.id, kind=fact.kind.value, text=fact.text, source=fact.source.locator
    )


def _refused(fact: RejectedFact) -> ProposedFact:
    lines = ", ".join(str(n) for n in fact.lines)
    return ProposedFact(
        kind=fact.kind.value, text=fact.text, source=f"line {lines}", reason=fact.reason
    )


class EngineResumeImporter:
    """Resume upload -> versioned fact bank, read by script + AI (ON1, ON2).

    * The script's facts are saved at once as a new fact-bank version; the profile's
      contact details are seeded from the resume only when the member has no profile.
    * The AI then reads the same lines on the member's metered driver
      (:func:`~snoozehire.app.resume_import.read_with_ai`: T7 budget through the policy
      layer, kill switch checked first). Its facts traceable to the resume wait, with
      the refused ones and their reasons, until the member ticks the ones to keep
      (:meth:`confirm_ai`); only those are saved, as one more version.
    * The wizard asks for the Claude token after the resume, so :meth:`read_with_ai`
      lets the AI read the kept upload again once the token is there."""

    def __init__(self, engine: Engine) -> None:
        self._engine = engine
        self._latest: dict[MemberId, ResumeImportSummary] = {}
        self._pending: dict[MemberId, AiProposal] = {}

    def _folder(self, member_id: MemberId) -> Path:
        return member_dir(self._engine.settings.data_dir, member_id) / "imports"

    async def import_resume(
        self, member_id: MemberId, file_name: str, content: bytes, fmt: ImportFormat
    ) -> ResumeImportSummary:
        """Import ``content``; raises ``ValueError`` with a readable message."""
        folder = self._folder(member_id)
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / f"resume-{uuid.uuid4().hex[:8]}{_SUFFIX.get(fmt, '.bin')}"
        path.write_bytes(content)
        latest = await self._engine.fact_banks.latest(member_id)
        version = (latest.version + 1) if latest is not None else 1
        try:
            result, lines = await asyncio.to_thread(
                read_resume, path, member_id=member_id, fmt=fmt, version=version
            )
        except Exception as exc:
            path.unlink(missing_ok=True)  # an unreadable upload is not kept (PV3)
            msg = f"could not read {file_name}: {exc}"
            raise ValueError(msg) from exc
        self._pending.pop(member_id, None)  # a new resume replaces the old proposal
        saved = await self._engine.fact_banks.save(result.fact_bank)
        if result.contact is not None and await self._engine.profiles.latest(member_id) is None:
            await self._engine.profiles.save(
                Profile(member_id=member_id, version=1, contact=result.contact)
            )
        summary = _bank_summary(saved, file_name, fmt, "; ".join(result.warnings[:3]))
        return await self._read_with_ai(member_id, summary, replace(result, fact_bank=saved), lines)

    async def read_with_ai(self, member_id: MemberId) -> ResumeImportSummary:
        """Let the AI read the member's latest upload again (kept under ``imports``);
        raises ``LookupError`` when there is none."""
        bank = await self._engine.fact_banks.latest(member_id)
        source = bank.items[0].source if bank is not None and bank.items else None
        name = source.file_name if source is not None else ""
        path = self._folder(member_id) / name if name and PurePath(name).name == name else None
        if bank is None or source is None or path is None or not path.is_file():
            msg = "Upload your resume first: there is no uploaded file to read."
            raise LookupError(msg)
        try:
            result, lines = await asyncio.to_thread(
                read_resume, path, member_id=member_id, fmt=source.format, version=bank.version
            )
        except Exception as exc:
            msg = f"The uploaded resume can no longer be read ({type(exc).__name__})."
            raise LookupError(msg) from exc
        previous = self._latest.get(member_id)
        summary = _bank_summary(
            bank,
            previous.file_name if previous is not None else source.file_name,
            source.format,
            previous.detail if previous is not None else "",
        )
        # The AI sees the current bank (edited years, facts kept earlier), not a re-parse.
        return await self._read_with_ai(member_id, summary, replace(result, fact_bank=bank), lines)

    async def _read_with_ai(
        self,
        member_id: MemberId,
        summary: ResumeImportSummary,
        result: ImportResult,
        lines: Sequence[SourceLine],
    ) -> ResumeImportSummary:
        proposal = await read_resume_with_ai(self._engine, member_id, result, lines)
        if proposal.accepted:
            self._pending[member_id] = proposal
        else:
            self._pending.pop(member_id, None)
        summary = summary.model_copy(
            update={
                "ai_ran": proposal.ran,
                "ai_note": proposal.note,
                "ai_facts": [_shown(f) for f in proposal.accepted],
                "ai_rejected": [_refused(r) for r in proposal.rejected],
                "ai_added": 0,
            }
        )
        self._latest[member_id] = summary
        return summary

    async def confirm_ai(self, member_id: MemberId, keep: Sequence[str]) -> ResumeImportSummary:
        """Save the waiting AI facts whose IDs are in ``keep`` as a new fact-bank version
        (checked again against the current bank) and drop the rest; raises
        ``LookupError`` when none are waiting."""
        proposal = self._pending.pop(member_id, None)
        summary = self._latest.get(member_id)
        if proposal is None or summary is None:
            msg = "No facts from the AI are waiting for you."
            raise LookupError(msg)
        wanted = set(keep)
        chosen = [f for f in proposal.accepted if f.id in wanted]
        bank = await self._engine.fact_banks.latest(member_id)
        files = {i.source.file_name for i in bank.items} if bank is not None else set[str]()
        if chosen and (bank is None or chosen[0].source.file_name not in files):
            self._latest[member_id] = summary.model_copy(update={"ai_facts": []})
            msg = "Your resume changed since the AI read it; let the AI read it again."
            raise LookupError(msg)
        update: dict[str, object] = {"ai_facts": [], "ai_added": 0}
        if chosen and bank is not None:
            merged, added = add_ai_facts(bank, chosen)
            if added:
                saved = await self._engine.fact_banks.save(merged)
                update.update(
                    _bank_summary(saved, summary.file_name, summary.format).model_dump(
                        include={"facts", "skills", "fact_bank_version"}
                    )
                )
                update["ai_added"] = len(added)
        summary = summary.model_copy(update=update)
        self._latest[member_id] = summary
        return summary

    async def latest(self, member_id: MemberId) -> ResumeImportSummary | None:
        """The member's latest import: this process's, else rebuilt from the stored fact
        bank, so a console restart does not undo the resume step. None before any upload."""
        summary = self._latest.get(member_id)
        if summary is not None:
            return summary
        bank = await self._engine.fact_banks.latest(member_id)
        if bank is None or not bank.items:
            return None
        source = bank.items[0].source
        return _bank_summary(bank, source.file_name, source.format)


def _bank_summary(
    bank: FactBank, file_name: str, fmt: ImportFormat, detail: str = ""
) -> ResumeImportSummary:
    return ResumeImportSummary(
        file_name=file_name,
        format=fmt,
        facts=len(bank.items),
        skills=sorted({i.text for i in bank.items if i.kind is FactKind.SKILL}),
        fact_bank_version=bank.version,
        detail=detail,
    )


class EngineHealthProbe:
    """Connector health (ON7); results never include secret values (SEC1)."""

    def __init__(self, engine: Engine) -> None:
        self._engine = engine

    async def check(
        self, member_id: MemberId | None, *, live: bool = True
    ) -> list[ConnectorHealth]:
        """The store, and for a member their LinkedIn session; with ``live`` also their
        mailbox login and Claude token, which take seconds (the setup pages skip them)."""
        results: list[ConnectorHealth] = []
        try:
            async with self._engine.db.session() as session:
                await session.execute(text("SELECT 1"))
            results.append(ConnectorHealth(name="store", ok=True, detail="database reachable"))
        except Exception as exc:
            results.append(ConnectorHealth(name="store", ok=False, detail=type(exc).__name__))
        if member_id is None:
            return results
        for site, cookie in (
            ("linkedin", LINKEDIN_SESSION_COOKIE),
            ("naukri", NAUKRI_SESSION_COOKIE),
        ):
            signed_in = await self._signed_in(member_id, site, cookie)
            if signed_in is not None:
                results.append(signed_in)
        if not live:
            return results
        mail = self._engine.mail(member_id)
        if mail is not None:
            results.append(await mail.health())
        driver = self._engine.driver
        if isinstance(driver, ClaudeCodeDriver | WorkerDriver):
            results.append(await driver.check(member_id))
        return results

    async def _signed_in(
        self, member_id: MemberId, site: str, cookie: tuple[str, str]
    ) -> ConnectorHealth | None:
        """Signed in to ``site`` (LinkedIn, Naukri) in the member's persistent profile (a
        cookie check, no browser). None for a worker's browser (CDP) or an ephemeral
        one: not knowable from here."""
        try:
            settings = self._engine.sessions.browser_settings(member_id)
        except Exception:
            return None
        if settings.mode is not BrowserMode.PERSISTENT:
            return None
        profile = settings.profile_dir or default_profile_dir(
            self._engine.settings.data_dir, member_id
        )
        host, name = cookie
        signed_in = await asyncio.to_thread(has_live_cookie, profile, host, name, now=utc_now())
        detail = "signed in" if signed_in else "not signed in in the SnoozeHire browser"
        return ConnectorHealth(name=site, ok=signed_in, detail=detail)


def open_database(settings: EngineSettings) -> Database:
    """The engine's database for ``settings`` (SQLite in the data directory by default)."""
    if settings.database_url:
        return Database.open(settings.database_url)
    return Database.for_sqlite_file(settings.data_dir / DATABASE_FILE)


@dataclass(frozen=True, slots=True)
class ConsoleEngine:
    """The console's dependencies, the engine behind them and its runtime (started by
    the console app's lifespan; close the engine directly when it never started)."""

    deps: ConsoleDeps
    engine: Engine
    runtime: EngineRuntime


def server_members(data_dir: Path, environ: Mapping[str, str] | None = None) -> list[MemberInfo]:
    """Members from deploy's ``server.yaml`` (``SNOOZEHIRE_SERVER_CONFIG``), if present."""
    env = os.environ if environ is None else environ
    path = Path(env.get("SNOOZEHIRE_SERVER_CONFIG") or data_dir / "server.yaml")
    if not path.is_file():
        return []
    raw: object = yaml.safe_load(path.read_text("utf-8")) or {}
    return list(ServerConfig.model_validate(raw).members)


def build_console_deps(settings: ConsoleSettings) -> ConsoleDeps:
    """The ``console serve`` factory: :func:`build_console` with the run mode's vault."""
    return build_console(settings).deps


def build_console(
    settings: ConsoleSettings,
    *,
    secrets: SecretStore | None = None,
    driver: BrainDriver | None = None,
) -> ConsoleEngine:
    """The console's dependencies on the real engine (see the module docstring).

    ``secrets`` defaults to the vault for the run mode: the OS keychain on a laptop
    (encrypted database store when there is none), the encrypted store on a server.
    ``driver`` defaults to the engine's Claude Code driver (tests pass a FakeDriver)."""
    data_dir = settings.data_dir or default_data_dir()
    mode = settings.mode
    provider = FileConfigProvider(data_dir, mode=mode)
    engine_settings = EngineSettings.from_env(data_dir, mode=mode)
    db = open_database(engine_settings)
    vault = secrets or open_secret_store(mode, db=db, kek_file=kek_path(data_dir))
    relay = DispatchRelay()
    engine = build_engine(
        engine_settings, configs=provider, secrets=vault, db=db, notifier=relay, driver=driver
    )
    configs = FileConfigStore(provider)
    seed = (
        MemberInfo(
            id=settings.laptop_member_id,
            display_name=settings.laptop_display_name,
            role=MemberRole.ADMIN,
        )
        if mode is RunMode.LAPTOP
        else None
    )
    # E6: alerts, their dismissals and the per-channel dedupe survive a restart.
    log = SqlNotificationLog(db)
    members = FileMemberDirectory(
        data_dir / "members.json",
        seed=seed,
        authoritative=server_members(data_dir) if mode is RunMode.SERVER else (),
    )

    async def active_members() -> list[MemberId]:
        return [m.id for m in await members.list_members() if m.active]

    # H10: on a laptop the run window keeps the machine awake; a server never sleeps.
    keep_awake = KeepAwakeController() if mode is RunMode.LAPTOP else None
    runtime = EngineRuntime(engine, members=active_members, keep_awake=keep_awake)
    # TM4: on a laptop the member signs in to LinkedIn in a window of their own
    # SnoozeHire profile; a server member uses the noVNC view of their worker instead.
    sign_in = LocalSignInLauncher(engine) if mode is RunMode.LAPTOP else None

    @asynccontextmanager
    async def lifespan() -> AsyncGenerator[None]:
        if mode is RunMode.LAPTOP:
            # A fresh laptop install has no tables; upgrade() backs up existing data first.
            await engine.prepare(migrate=True)
        await runtime.start()
        try:
            yield
        finally:
            if sign_in is not None:
                await sign_in.close_all()
            await runtime.stop()

    # E6, H7: the console log first, then email to the member's own address, then
    # WhatsApp when the admin set it up; the engine's pauses, kill switch, parked jobs,
    # mail and LinkedIn alerts reach the same dispatcher through the relay.
    email = email_channel(engine, configs)
    channels: list[Notifier] = [email]
    whatsapp_settings = load_whatsapp_settings(data_dir)
    whatsapp = (
        build_whatsapp(
            whatsapp_settings, engine=engine, secrets=vault, members=members, configs=configs
        )
        if whatsapp_settings is not None
        else None
    )
    if whatsapp is not None and whatsapp.webhook.settings.enabled:
        channels.append(whatsapp.notifier)
    dispatcher = NotificationDispatcher(
        log=log,
        kill_switch=engine.policy.kill_switch,
        audit=engine.audit,
        channels=channels,
    )
    relay.target = dispatcher
    runtime.maintenance.digests = DigestSender(email=email, configs=provider)
    # E7: "Sync now" and the hourly sync from the maintenance timer share one sync.
    sheets = sheet_sync(engine, configs, vault)
    runtime.maintenance.sheets = SheetSyncer(
        sync=sheets, store=engine.store, configs=provider, audit=engine.audit
    )
    deps = ConsoleDeps(
        store=engine.store,
        policy=engine.policy,
        audit=engine.audit,
        secrets=vault,
        members=members,
        configs=configs,
        runner=EngineRunController(engine, runtime, notifier=relay),
        resumes=EngineResumeImporter(engine),
        health=EngineHealthProbe(engine),
        sign_in=sign_in,
        profiles=engine.profiles,
        fact_banks=engine.fact_banks,
        # BF4/B5: the settings page edits the account table the sessions sign in from.
        accounts=engine.accounts.book if engine.accounts is not None else None,
        # ADR-0005, approve once: the same files the job workflow pins from.
        site_approvals=engine.services.site_approvals(),
        # The live view: the same in-memory board the workflow and the sessions publish to,
        # the AI turns each job used (read-only) and today's mail counts.
        live=engine.services.live,
        budgets=engine.policy,
        mail_counts=SqlMailCounts(engine.db),
        notifications=log,
        dispatcher=dispatcher,
        policy_notifies=True,
        sheet_sync=sheets,
        runs=SqlRunLog(engine.db),
        # ON8: questions skipped after a Naukri application went out, answered once.
        waiting=FileWaitingAnswers(engine.qa_banks),
        # O3/O4: drafts kept while sending is off, and the sent log (read-only page).
        outreach=SqlOutreachStore(engine.db),
        # X6: the learned proposals, accepted or rejected by the member (never silently).
        proposals=ProposalBook(data_dir),
        # Served on its own port by ``console serve --server`` (Funnel), never mounted
        # on the console app itself.
        whatsapp_webhook=whatsapp.webhook if whatsapp is not None else None,
        lifespan=lifespan,
    )
    return ConsoleEngine(deps=deps, engine=engine, runtime=runtime)


def install() -> None:
    """Register :func:`build_console_deps` with ``snoozehire console serve``."""
    from snoozehire.console.wiring import set_deps_factory

    set_deps_factory(build_console_deps)
