"""Console <-> engine wiring (BUILD_BRIEF section 5, ADR-0008, H8, H9, ON1, ON7, TM5).

:func:`build_console_deps` is the factory ``snoozehire console serve`` uses (registered
by :func:`install`; :mod:`snoozehire.console.wiring` falls back to it). It builds the
console's ports on the real engine: the SQL store, policy, audit log and vault, plus

* :class:`FileMemberDirectory`: members in ``<data_dir>/members.json`` (TM6);
* :class:`FileConfigStore`: each member's validated YAML config (G1, G2);
* :class:`EngineRunController`: "run now" and "resume parked" run the job workflow in
  the console's process (laptop mode), with the kill switch, pauses, caps and run
  windows checked again by the workflow and the policy layer;
* :class:`EngineResumeImporter`: resume upload -> fact bank (ON1, ON2);
* :class:`EngineHealthProbe`: store, mailbox and Claude token checks (ON7);
* the notification dispatcher (E6, H7): the console log plus the ``email`` channel to
  the member's own address (:func:`email_channel`). The engine's own alerts (pauses,
  the kill switch, parked jobs) reach it through :class:`DispatchRelay`, so a member
  with only email learns about an auto-pause.

The schema must exist (``snoozehire store migrate``); nothing here migrates.
"""

from __future__ import annotations

import asyncio
import json
import os
import uuid
from collections.abc import AsyncGenerator, Coroutine, Mapping, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import cast

import yaml
from filelock import FileLock
from sqlalchemy import text

from snoozehire.config import FileConfigProvider
from snoozehire.config.paths import DATABASE_FILE, kek_path, member_dir
from snoozehire.console.context import ConsoleDeps
from snoozehire.console.ports import ResumeImportSummary
from snoozehire.console.settings import ConsoleSettings
from snoozehire.console.wiring import default_data_dir
from snoozehire.contracts._base import MemberId, OpportunityId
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
    NotifyResult,
    SecretStore,
    is_reserved_member_id,
)
from snoozehire.contracts.errors import ConfigError
from snoozehire.contracts.jobs import LifecycleState
from snoozehire.contracts.policy import ModuleName
from snoozehire.contracts.resume import ImportFormat, Profile
from snoozehire.driver.claude_code import ClaudeCodeDriver
from snoozehire.notify.dispatcher import NotificationDispatcher
from snoozehire.notify.email_digest import EmailNotifier, InMemoryDigestQueue
from snoozehire.notify.log import InMemoryNotificationLog
from snoozehire.profile import import_resume
from snoozehire.server.keepawake import KeepAwakeController
from snoozehire.spine.workflow import JobRunStatus
from snoozehire.store.db import Database
from snoozehire.vault import open_secret_store

from .engine import Engine, EngineSettings, build_engine
from .runtime import EngineRuntime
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

_APPLY_STATES = (LifecycleState.SCREENED_ELIGIBLE, LifecycleState.PREPARED)
_SUFFIX = {
    ImportFormat.PDF: ".pdf",
    ImportFormat.DOCX: ".docx",
    ImportFormat.LATEX: ".tex",
    ImportFormat.MARKDOWN: ".md",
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


class EngineRunController:
    """ "Run now" and "resume parked" (H8, H9): queued on the durable spine while the
    runtime runs (``console serve``), else run inline in this process."""

    def __init__(self, engine: Engine, runtime: EngineRuntime | None = None) -> None:
        self._engine = engine
        self._runtime = runtime
        self._tasks: set[asyncio.Task[object]] = set()

    def _spawn(self, coro: Coroutine[object, object, object]) -> None:
        task = asyncio.ensure_future(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    @property
    def durable(self) -> bool:
        """True when jobs go to the DBOS spine (H3)."""
        return self._runtime is not None and self._runtime.running

    async def _run_one(self, member_id: MemberId, opportunity_id: OpportunityId) -> bool:
        """Queue or run one job; False when the run stopped (kill switch, pause)."""
        if self._runtime is not None and self._runtime.running:
            await self._runtime.submit(member_id, opportunity_id)
            return True
        if not self._engine.tool_server.running:
            await self._engine.start()  # tier-2 runs need the tool server
        report = await self._engine.run_job(member_id, opportunity_id)
        return report.status is not JobRunStatus.STOPPED

    async def _apply_all(self, member_id: MemberId, run_id: str) -> None:
        del run_id
        store = self._engine.store
        for opp in await store.list_for_member(member_id, states=_APPLY_STATES, parked=False):
            if not await self._run_one(member_id, opp.id):
                return

    async def run_now(self, member_id: MemberId, module: ModuleName | None) -> str:
        """Queue the apply run now; other modules run on their schedules (spine)."""
        run_id = f"run-{uuid.uuid4().hex[:12]}"
        if module in (None, ModuleName.APPLY):
            self._spawn(self._apply_all(member_id, run_id))
        return run_id

    async def resume_parked(
        self,
        member_id: MemberId,
        opportunity_id: OpportunityId,
        *,
        step: str | None,
        inputs: Mapping[str, str],
    ) -> None:
        """Continue the resolved job; the workflow skips finished steps (H9)."""
        del step, inputs  # the workflow re-plans from the stored state
        self._spawn(self._run_one(member_id, opportunity_id))

    async def drain(self) -> None:
        """Wait for every queued run (tests, shutdown)."""
        while self._tasks:
            await asyncio.gather(*list(self._tasks), return_exceptions=True)


class EngineResumeImporter:
    """Resume upload -> versioned fact bank (ON1, ON2); the profile's contact details
    are seeded from the resume only when the member has no profile yet."""

    def __init__(self, engine: Engine) -> None:
        self._engine = engine
        self._latest: dict[MemberId, ResumeImportSummary] = {}

    async def import_resume(
        self, member_id: MemberId, file_name: str, content: bytes, fmt: ImportFormat
    ) -> ResumeImportSummary:
        """Import ``content``; raises ``ValueError`` with a readable message."""
        folder = member_dir(self._engine.settings.data_dir, member_id) / "imports"
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / f"resume-{uuid.uuid4().hex[:8]}{_SUFFIX.get(fmt, '.bin')}"
        path.write_bytes(content)
        latest = await self._engine.fact_banks.latest(member_id)
        version = (latest.version + 1) if latest is not None else 1
        try:
            result = await asyncio.to_thread(
                import_resume, path, member_id=member_id, version=version
            )
        except Exception as exc:
            msg = f"could not read {file_name}: {exc}"
            raise ValueError(msg) from exc
        saved = await self._engine.fact_banks.save(result.fact_bank)
        if result.contact is not None and await self._engine.profiles.latest(member_id) is None:
            await self._engine.profiles.save(
                Profile(member_id=member_id, version=1, contact=result.contact)
            )
        skills = sorted({i.text for i in saved.items if i.kind.value == "skill"})
        summary = ResumeImportSummary(
            file_name=file_name,
            format=fmt,
            facts=len(saved.items),
            skills=skills,
            fact_bank_version=saved.version,
            detail="; ".join(result.warnings[:3]),
        )
        self._latest[member_id] = summary
        return summary

    async def latest(self, member_id: MemberId) -> ResumeImportSummary | None:
        """The member's latest import in this process, or None."""
        return self._latest.get(member_id)


class EngineHealthProbe:
    """Connector health (ON7); results never include secret values (SEC1)."""

    def __init__(self, engine: Engine) -> None:
        self._engine = engine

    async def check(self, member_id: MemberId | None) -> list[ConnectorHealth]:
        """The store, and for a member their mailbox and Claude token."""
        results: list[ConnectorHealth] = []
        try:
            async with self._engine.db.session() as session:
                await session.execute(text("SELECT 1"))
            results.append(ConnectorHealth(name="store", ok=True, detail="database reachable"))
        except Exception as exc:
            results.append(ConnectorHealth(name="store", ok=False, detail=type(exc).__name__))
        if member_id is None:
            return results
        mail = self._engine.mail(member_id)
        if mail is not None:
            results.append(await mail.health())
        driver = self._engine.driver
        if isinstance(driver, ClaudeCodeDriver | WorkerDriver):
            results.append(await driver.check(member_id))
        return results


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
    settings: ConsoleSettings, *, secrets: SecretStore | None = None
) -> ConsoleEngine:
    """The console's dependencies on the real engine (see the module docstring).

    ``secrets`` defaults to the vault for the run mode: the OS keychain on a laptop
    (encrypted database store when there is none), the encrypted store on a server."""
    data_dir = settings.data_dir or default_data_dir()
    mode = settings.mode
    provider = FileConfigProvider(data_dir, mode=mode)
    engine_settings = EngineSettings.from_env(data_dir, mode=mode)
    db = open_database(engine_settings)
    vault = secrets or open_secret_store(mode, db=db, kek_file=kek_path(data_dir))
    relay = DispatchRelay()
    engine = build_engine(engine_settings, configs=provider, secrets=vault, db=db, notifier=relay)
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
    log = InMemoryNotificationLog()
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

    @asynccontextmanager
    async def lifespan() -> AsyncGenerator[None]:
        await runtime.start()
        try:
            yield
        finally:
            await runtime.stop()

    # E6, H7: the console log first, then email to the member's own address; the
    # engine's pauses and kill switch reach the same dispatcher through the relay.
    dispatcher = NotificationDispatcher(
        log=log,
        kill_switch=engine.policy.kill_switch,
        audit=engine.audit,
        channels=[email_channel(engine, configs)],
    )
    relay.target = dispatcher
    deps = ConsoleDeps(
        store=engine.store,
        policy=engine.policy,
        audit=engine.audit,
        secrets=vault,
        members=members,
        configs=configs,
        runner=EngineRunController(engine, runtime),
        resumes=EngineResumeImporter(engine),
        health=EngineHealthProbe(engine),
        notifications=log,
        dispatcher=dispatcher,
        policy_notifies=True,
        lifespan=lifespan,
    )
    return ConsoleEngine(deps=deps, engine=engine, runtime=runtime)


def install() -> None:
    """Register :func:`build_console_deps` with ``snoozehire console serve``."""
    from snoozehire.console.wiring import set_deps_factory

    set_deps_factory(build_console_deps)
