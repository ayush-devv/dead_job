"""The run report log (H5, T4) for every member, over :class:`RunLogRepository`.

:class:`SqlRunLog` is what the spine writes scheduled runs and job outcomes to (it
satisfies ``snoozehire.spine.services.RunLog``) and what the console and
``snoozehire policy status`` read recent runs from. :func:`describe_run` turns one run
into the line both show.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime, timedelta
from typing import Any, cast

from pydantic import JsonValue

from snoozehire.contracts._base import utc_now

from .db import Database
from .repositories import RunLogRepository

__all__ = ["STALE_RUN", "SqlRunLog", "describe_run"]

_SCAN = 200
"""How many recent rows :meth:`SqlRunLog.recent_runs` picks from."""

STALE_RUN = timedelta(hours=12)
"""A run still ``running`` this long after it started is closed as ``interrupted`` when
the next run of its module opens (a long apply run takes a few hours at most)."""


class SqlRunLog:
    """Run reports in the ``run_logs`` table, scoped per member (TM2)."""

    def __init__(self, db: Database) -> None:
        self._db = db

    def _repo(self, member_id: str) -> RunLogRepository:
        return RunLogRepository(self._db, member_id)

    async def open_run(
        self, member_id: str, run_id: str, module: str, *, jobs: int | None = None
    ) -> None:
        """Open a run (idempotent); ``jobs``: how many job workflows it started. The
        module's runs still ``running`` after :data:`STALE_RUN` are closed as
        ``interrupted``: seen live, apply runs whose jobs were already queued under an
        earlier run never got their reports and stayed ``running`` for good."""
        repo = self._repo(member_id)
        await repo.open(run_id, module, jobs=jobs)
        await repo.interrupt_running(
            f"still running {STALE_RUN.total_seconds() / 3600:g} hours later",
            module=module,
            started_before=utc_now() - STALE_RUN,
        )

    async def interrupt_running(self, member_id: str, reason: str) -> int:
        """Close every run of the member still ``running`` as ``interrupted`` (at engine
        start, nothing of this process runs yet); returns how many."""
        return await self._repo(member_id).interrupt_running(reason)

    async def close_run(
        self, member_id: str, run_id: str, *, status: str, summary: Mapping[str, JsonValue]
    ) -> None:
        """Close a module run with its report."""
        await self._repo(member_id).close(run_id, status=status, summary=summary)

    async def add_job(
        self,
        member_id: str,
        run_id: str,
        opportunity_id: str,
        entry: Mapping[str, JsonValue],
        usage: Mapping[str, JsonValue],
    ) -> None:
        """Record one job workflow's outcome and model usage on its run."""
        await self._repo(member_id).add_job(run_id, opportunity_id, entry, usage)

    async def recent_runs(self, member_id: str, *, limit: int = 10) -> list[dict[str, Any]]:
        """The member's recent runs, newest first, each with a one-line ``text`` (see
        :func:`describe_run`): the newest run of every module, then older apply runs,
        up to ``limit``. A mail check every 45 minutes so never hides what the
        overnight apply run did."""
        runs = await self._repo(member_id).recent(limit=_SCAN)
        chosen: list[dict[str, Any]] = []
        seen: set[str] = set()
        for run in runs:
            if run["module"] not in seen:
                seen.add(run["module"])
                chosen.append(run)
        for run in runs:
            if len(chosen) >= limit:
                break
            if run["module"] == "apply" and run not in chosen:
                chosen.append(run)
        chosen.sort(key=lambda run: run["started_at"], reverse=True)
        return [{**run, "text": describe_run(run)} for run in chosen[:limit]]


def _tokens(value: object) -> str:
    count = float(value) if isinstance(value, int | float) else 0.0
    if count >= 1_000_000:
        return f"{count / 1_000_000:.1f}M"
    if count >= 1_000:
        return f"{count / 1_000:.0f}k"
    return str(int(count))


def _counts(values: object) -> str:
    if not isinstance(values, dict) or not values:
        return ""
    pairs = cast("dict[str, object]", values).items()
    return ", ".join(f"{k.replace('_', ' ')} {v}" for k, v in pairs if isinstance(v, int))


def _apply_text(summary: Mapping[str, Any], usage: Mapping[str, Any]) -> str:
    parts = [f"{summary.get('applied', 0)} applied"]
    if summary.get("unknown"):
        parts.append(f"{summary['unknown']} unconfirmed")
    for label in ("parked", "skipped"):
        counts: object = summary.get(label)
        if isinstance(counts, dict) and counts:
            values = cast("dict[str, object]", counts)
            total = sum(v for v in values.values() if isinstance(v, int))
            parts.append(f"{label} {total} ({_counts(values)})")
    parts.append(f"{summary.get('errors', 0)} errors")
    expected = summary.get("jobs_expected")
    if isinstance(expected, int) and expected:
        parts.append(f"{summary.get('jobs_done', 0)}/{expected} jobs done")
    tokens_in = sum(
        int(usage.get(k, 0) or 0)
        for k in ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens")
    )
    text = "; ".join(parts) + f"; tokens {_tokens(tokens_in)} in / "
    text += f"{_tokens(usage.get('output_tokens', 0))} out"
    estimate = summary.get("estimate")
    if isinstance(estimate, dict):
        guess = cast("dict[str, object]", estimate).get("input_tokens", 0)
        text += f" (estimated {_tokens(guess)} in)"
    cost = usage.get("cost_usd")
    if isinstance(cost, int | float) and cost:
        text += f", about ${cost:.2f} API-equivalent"
    return text


def _module_text(summary: Mapping[str, Any]) -> str:
    if summary.get("error"):
        return f"error: {summary['error']}"
    parts: list[str] = []
    for key, value in summary.items():
        if key in {"run_id", "member_id"}:
            continue
        if isinstance(value, bool):
            continue
        if isinstance(value, int):
            parts.append(f"{key.replace('_', ' ')} {value}")
        elif counts := _counts(cast("object", value)):
            parts.append(f"{key.replace('_', ' ')}: {counts}")
    return "; ".join(parts[:12]) or "no report"


def describe_run(run: Mapping[str, Any]) -> str:
    """One line for a run: when, module, status and its H5/T4 report."""
    started = run.get("started_at")
    when = started.strftime("%Y-%m-%d %H:%M") if isinstance(started, datetime) else "?"
    summary = cast("Mapping[str, Any]", run.get("summary") or {})
    usage = cast("Mapping[str, Any]", run.get("usage") or {})
    module = str(run.get("module", "?"))
    body = _apply_text(summary, usage) if module == "apply" else _module_text(summary)
    return f"{when} {module} {run.get('status', '?')}: {body}"
