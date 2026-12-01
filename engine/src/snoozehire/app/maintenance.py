"""Housekeeping of the long-running engine (H10, PV3, PV6).

:class:`RuntimeMaintenance` runs on a timer inside
:class:`~snoozehire.app.runtime.EngineRuntime`:

* **keep-awake (H10):** while any active member's run window with ``keep_awake`` is
  open, the laptop is held awake through the platform's own power API
  (:mod:`snoozehire.server.keepawake`). The hold is released as soon as no window is
  open, and on shutdown.
* **retention (PV3):** once a day per member, other people's personal data older than
  ``privacy.third_party_retention_days`` is deleted
  (:func:`~snoozehire.store.retention.prune_third_party_data`), along with old entries
  of the member's mail sent log and of the in-process outreach store behind the
  ``send_email`` tool.
* **evidence retention (PV6):** in the same daily pass, the member's step traces, and
  the screenshots and pages of runs that ended without a submit, older than
  ``evidence.trace_retention_days`` are deleted from the evidence folder
  (:func:`~snoozehire.browser.evidence.prune_evidence`); proof of an application
  (confirmations, the pre-submit page and screenshot) stays.
* **digest (E6):** each member's daily email digest once their ``notify.digest_hour``
  has passed, when the console wired one (:attr:`RuntimeMaintenance.digests`).
* **sheet sync (E7):** each member's Google Sheet, for members who enabled it, when the
  console wired the sync (:attr:`RuntimeMaintenance.sheets`).

A member whose config does not load is skipped; a failing step is logged and never
raised into the runtime.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Protocol, runtime_checkable

from snoozehire.browser.evidence import prune_evidence, safe_segment
from snoozehire.config.paths import sent_log_path
from snoozehire.contracts._base import MemberId, utc_now
from snoozehire.contracts.config import ConfigProvider, SnoozeHireConfig
from snoozehire.contracts.policy import AuditEvent, AuditSink
from snoozehire.mail.sent_log import JsonlSentLog
from snoozehire.server.keepawake import KeepAwakeController
from snoozehire.store.db import Database
from snoozehire.store.retention import prune_third_party_data

from .engine import Engine

__all__ = [
    "DigestTicker",
    "MaintenanceReport",
    "MemberLister",
    "PrunableStore",
    "RuntimeMaintenance",
    "SheetTicker",
]

_log = logging.getLogger(__name__)

type MemberLister = Callable[[], Awaitable[Sequence[MemberId]]]
"""Returns the IDs of every active member (the console's member directory)."""


@runtime_checkable
class PrunableStore(Protocol):
    """A store of other people's data that is not a database table (PV3)."""

    async def prune(self, member_id: MemberId, before: datetime) -> int:
        """Forget the member's records older than ``before``; returns how many went."""
        ...


@runtime_checkable
class DigestTicker(Protocol):
    """Sends a member's daily digest when it is due (E6)."""

    async def tick(self, member_id: MemberId, now: datetime) -> bool:
        """Send today's digest if due; True when one was delivered."""
        ...


@runtime_checkable
class SheetTicker(Protocol):
    """Pushes a member's monitoring sheet to their Google Sheet when it is due (E7)."""

    async def tick(self, member_id: MemberId, now: datetime) -> bool:
        """Sync if due; True when the rows were written."""
        ...


@dataclass(slots=True)
class MaintenanceReport:
    """What one maintenance tick did."""

    awake: bool | None = None
    """Whether the machine is held awake (None: keep-awake is not managed here)."""
    pruned: dict[MemberId, int] = field(default_factory=dict[MemberId, int])
    """Rows and sent-log records removed per member pruned on this tick (PV3)."""
    traces: dict[MemberId, int] = field(default_factory=dict[MemberId, int])
    """Expired step traces deleted per member pruned on this tick (PV6)."""
    digests: list[MemberId] = field(default_factory=list[MemberId])
    """Members whose daily digest went out on this tick (E6)."""
    sheets: list[MemberId] = field(default_factory=list[MemberId])
    """Members whose Google Sheet was synced on this tick (E7)."""


class RuntimeMaintenance:
    """Keep-awake during run windows (H10) and the daily retention prune (PV3, PV6)."""

    def __init__(
        self,
        *,
        db: Database,
        configs: ConfigProvider,
        members: MemberLister,
        data_dir: Path,
        audit: AuditSink | None = None,
        keep_awake: KeepAwakeController | None = None,
        clock: Callable[[], datetime] = utc_now,
        prune_every: timedelta = timedelta(days=1),
        stores: Sequence[PrunableStore] = (),
        evidence_root: Path | None = None,
    ) -> None:
        self._db = db
        self._configs = configs
        self._members = members
        self._data_dir = data_dir
        self._evidence_root = evidence_root if evidence_root is not None else data_dir / "evidence"
        self._audit = audit
        self._keep_awake = keep_awake
        self._clock = clock
        self._prune_every = prune_every
        self._stores = list(stores)
        self._pruned_at: dict[MemberId, datetime] = {}
        self.digests: DigestTicker | None = None
        """The daily email digest; the console sets it once its email channel exists."""
        self.sheets: SheetTicker | None = None
        """The scheduled Google Sheets sync; the console sets it (E7)."""

    @classmethod
    def for_engine(
        cls,
        engine: Engine,
        members: MemberLister,
        *,
        keep_awake: KeepAwakeController | None = None,
    ) -> RuntimeMaintenance:
        """Maintenance over ``engine``'s database, configs, audit log and clock, and the
        in-process outreach store of its ``send_email`` tool."""
        outreach = engine.send_email.outreach_store
        stores = [outreach] if isinstance(outreach, PrunableStore) else []
        return cls(
            db=engine.db,
            configs=engine.configs,
            members=members,
            data_dir=engine.settings.data_dir,
            audit=engine.audit,
            keep_awake=keep_awake,
            clock=engine.services.clock,
            stores=stores,
            evidence_root=engine.settings.evidence_root,
        )

    async def _active_configs(self) -> dict[MemberId, SnoozeHireConfig]:
        out: dict[MemberId, SnoozeHireConfig] = {}
        for member_id in await self._members():
            try:
                out[member_id] = self._configs.get(member_id)
            except Exception:  # one broken config never stops the others
                _log.warning("maintenance skips %s: its config does not load", member_id)
        return out

    async def tick(self) -> MaintenanceReport:
        """Refresh the keep-awake hold, then prune every member that is due."""
        configs = await self._active_configs()
        report = MaintenanceReport()
        try:
            report.awake = await self.refresh_keep_awake(configs)
        except Exception:
            _log.exception("could not update the keep-awake hold")
        now = self._clock()
        for member_id, config in configs.items():
            last = self._pruned_at.get(member_id)
            if last is not None and now - last < self._prune_every:
                continue
            # PV6 first and on its own: a failing PV3 prune never keeps traces forever.
            try:
                report.traces[member_id] = await self.prune_traces(member_id, config)
            except Exception:
                _log.exception("step trace prune failed for %s", member_id)
            try:
                report.pruned[member_id] = await self.prune(member_id, config)
            except Exception:
                _log.exception("retention prune failed for %s", member_id)
                continue
            self._pruned_at[member_id] = now
        await self._send_digests(configs, now, report)
        await self._sync_sheets(configs, now, report)
        return report

    async def _sync_sheets(
        self,
        configs: Mapping[MemberId, SnoozeHireConfig],
        now: datetime,
        report: MaintenanceReport,
    ) -> None:
        if self.sheets is None:
            return
        for member_id in configs:
            try:
                if await self.sheets.tick(member_id, now):
                    report.sheets.append(member_id)
            except Exception:
                _log.exception("sheet sync failed for %s", member_id)

    async def _send_digests(
        self,
        configs: Mapping[MemberId, SnoozeHireConfig],
        now: datetime,
        report: MaintenanceReport,
    ) -> None:
        if self.digests is None:
            return
        for member_id in configs:
            try:
                if await self.digests.tick(member_id, now):
                    report.digests.append(member_id)
            except Exception:
                _log.exception("daily digest failed for %s", member_id)

    async def refresh_keep_awake(
        self, configs: Mapping[MemberId, SnoozeHireConfig] | None = None
    ) -> bool | None:
        """Hold the machine awake while any active member's window with ``keep_awake``
        is open, release it otherwise (H10). None when keep-awake is not managed."""
        if self._keep_awake is None:
            return None
        active = configs if configs is not None else await self._active_configs()
        windows = [config.run_window for config in active.values()]
        # Acquire starts a helper process and release waits for it: off the event loop.
        return await asyncio.to_thread(self._keep_awake.update_any, windows, self._clock())

    async def prune(self, member_id: MemberId, config: SnoozeHireConfig) -> int:
        """Delete the member's third-party personal data past its retention (PV3)."""
        report = await prune_third_party_data(
            self._db,
            member_id,
            retention_days=config.privacy.third_party_retention_days,
            now=self._clock(),
            audit=self._audit,
        )
        records = await JsonlSentLog(sent_log_path(self._data_dir, member_id)).prune(report.cutoff)
        for store in self._stores:
            records += await store.prune(member_id, report.cutoff)
        return report.total + records

    async def prune_traces(self, member_id: MemberId, config: SnoozeHireConfig) -> int:
        """Delete the member's step traces older than ``evidence.trace_retention_days``
        (PV6); screenshots, saved pages and confirmations are kept. Returns how many
        traces went. The file walk runs off the event loop."""
        root = self._evidence_root / safe_segment(member_id)
        removed = await asyncio.to_thread(
            prune_evidence,
            root,
            trace_retention_days=config.evidence.trace_retention_days,
            now=self._clock(),
        )
        if removed and self._audit is not None:
            await self._audit.record(
                AuditEvent(
                    member_id=member_id,
                    actor="engine",
                    action="retention.prune",
                    target="step_traces",
                    outcome="pruned",
                    reason=f"older than {config.evidence.trace_retention_days} day(s) (PV6)",
                    details={"step_traces": len(removed)},
                    at=self._clock(),
                )
            )
        return len(removed)

    async def close(self) -> None:
        """Release the keep-awake hold (shutdown)."""
        if self._keep_awake is not None:
            await asyncio.to_thread(self._keep_awake.close)
