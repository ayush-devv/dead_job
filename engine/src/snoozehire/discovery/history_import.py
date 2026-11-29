"""Import prior application history during setup (ON10, A8).

So the agent never re-applies to jobs the member applied to before installing, setup
accepts a CSV export or a pasted list:

* **CSV** with a header row. Recognised columns (any case): company / employer /
  organization; role / title / position / job title; date / applied / applied on /
  date applied; url / link / job url; status.
* **Pasted lines** such as ``Acme - Backend Engineer``, ``Backend Engineer at Acme``,
  ``Acme | Backend Engineer | 2026-09-14`` or ``Acme, Backend Engineer``.

Each record becomes an opportunity that walks the lifecycle to ``submitted`` (and on to
``rejected``, ``interview``... when a status says so). Every step is recorded with the
reason "imported prior application history (ON10)" and the member as the actor, so the
history shows exactly what happened. The real application date is kept in
``extras["prior_applied_at"]``, which the A8 cooldown uses instead of the import time.
"""

from __future__ import annotations

import csv
import hashlib
import io
import re
from collections import deque
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time

from snoozehire.contracts.jobs import (
    LIFECYCLE_TRANSITIONS,
    POST_SUBMIT_STATES,
    ApplyRoute,
    ApplyRouteKind,
    JobPosting,
    LifecycleState,
    OpportunityStore,
    SourceKind,
    SourceRef,
    normalize_company,
    normalize_title,
)
from snoozehire.screening.history import PRIOR_APPLIED_AT

from .normalize import detect_portal

__all__ = [
    "HistoryParseResult",
    "ImportReport",
    "PriorApplication",
    "import_prior_history",
    "lifecycle_path",
    "parse_history_csv",
    "parse_history_text",
    "parse_loose_date",
]

_S = LifecycleState
_STATUS: Mapping[str, LifecycleState] = {
    "applied": _S.SUBMITTED,
    "submitted": _S.SUBMITTED,
    "sent": _S.SUBMITTED,
    "acknowledged": _S.ACKNOWLEDGED,
    "viewed": _S.VIEWED,
    "assessment": _S.ASSESSMENT,
    "test": _S.ASSESSMENT,
    "interview": _S.INTERVIEW,
    "interviewing": _S.INTERVIEW,
    "offer": _S.OFFER,
    "rejected": _S.REJECTED,
    "declined": _S.REJECTED,
    "not selected": _S.REJECTED,
    "withdrawn": _S.WITHDRAWN,
    "ghosted": _S.GHOSTED,
    "no response": _S.GHOSTED,
}
_COLUMNS: Mapping[str, tuple[str, ...]] = {
    "company": ("company", "employer", "organization", "organisation", "company name"),
    "title": ("role", "title", "position", "job title", "job", "role title"),
    "date": ("date", "applied", "applied on", "date applied", "applied at", "application date"),
    "url": ("url", "link", "job url", "job link", "posting"),
    "status": ("status", "stage", "outcome"),
}
_DATE_FORMATS = (
    "%Y-%m-%d",
    "%d/%m/%Y",
    "%d-%m-%Y",
    "%d %b %Y",
    "%d %B %Y",
    "%b %d, %Y",
    "%B %d, %Y",
)
_AVOID: frozenset[LifecycleState] = frozenset(
    {_S.UNKNOWN, _S.SUBMITTED_UNPLANNED, _S.SCREENED_SKIPPED, _S.SCREENED_CLOSED, _S.WITHDRAWN}
)
_ORDER = {state: index for index, state in enumerate(LifecycleState)}
REASON = "imported prior application history (ON10)"


@dataclass(frozen=True, slots=True)
class PriorApplication:
    """One application the member made before installing."""

    company: str
    title: str
    applied_on: date | None = None
    url: str | None = None
    status: LifecycleState = LifecycleState.SUBMITTED
    line: int = 0


@dataclass(frozen=True, slots=True)
class HistoryParseResult:
    """Parsed records plus a readable problem per rejected line."""

    records: list[PriorApplication]
    errors: list[str]


@dataclass(slots=True)
class ImportReport:
    """What :func:`import_prior_history` did."""

    created: int = 0
    merged: int = 0
    unchanged: int = 0
    errors: list[str] = field(default_factory=list[str])


def parse_loose_date(value: str) -> date | None:
    """Parse ISO, day-first numeric and month-name dates; None when unparseable."""
    text = value.strip()
    if not text:
        return None
    for fmt in _DATE_FORMATS:
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            continue
    return None


def _status(value: str) -> LifecycleState | None:
    key = value.strip().lower()
    if not key:
        return LifecycleState.SUBMITTED
    return _STATUS.get(key)


def _record(
    company: str, title: str, when: str, url: str, status: str, line: int
) -> PriorApplication | str:
    company, title = company.strip(), title.strip()
    if not company or not title:
        return f"line {line}: needs a company and a role"
    applied = parse_loose_date(when) if when.strip() else None
    if when.strip() and applied is None:
        return f"line {line}: cannot read the date {when.strip()!r}"
    state = _status(status)
    if state is None:
        return f"line {line}: unknown status {status.strip()!r}"
    link = url.strip() or None
    if link is not None and not link.startswith(("http://", "https://")):
        link = None
    return PriorApplication(company[:512], title[:512], applied, link, state, line)


def parse_history_csv(text: str) -> HistoryParseResult:
    """Parse a CSV export with a header row (ON10)."""
    reader = csv.DictReader(io.StringIO(text.lstrip("﻿")))
    headers = {h.strip().lower(): h for h in (reader.fieldnames or []) if h}
    picked = {
        name: next((headers[a] for a in aliases if a in headers), None)
        for name, aliases in _COLUMNS.items()
    }
    if picked["company"] is None or picked["title"] is None:
        return HistoryParseResult([], ["the CSV needs a company column and a role/title column"])
    records: list[PriorApplication] = []
    errors: list[str] = []
    for number, row in enumerate(reader, start=2):
        cells = {name: _cell(row, column) for name, column in picked.items()}
        if not any(cells.values()):
            continue
        result = _record(
            cells["company"], cells["title"], cells["date"], cells["url"], cells["status"], number
        )
        if isinstance(result, str):
            errors.append(result)
        else:
            records.append(result)
    return HistoryParseResult(records, errors)


def _cell(row: Mapping[str, str | None], column: str | None) -> str:
    if column is None:
        return ""
    value = row.get(column)
    return value.strip() if isinstance(value, str) else ""


_DATE_TAIL = re.compile(
    r"[\s,|(\-\u2013\u2014]+\(?(\d{4}-\d{2}-\d{2}|\d{1,2}[/-]\d{1,2}[/-]\d{4})\)?\s*$"
)
_AT = re.compile(r"^(?P<title>.+?)\s+(?:at|@)\s+(?P<company>.+)$", re.IGNORECASE)
_SPLIT = re.compile(r"\s*(?:\||\t|\s[-\u2013\u2014]\s|,)\s*")


def parse_history_text(text: str) -> HistoryParseResult:
    """Parse a pasted list, one application per line (ON10).

    ``Role at Company`` is read as such; otherwise the company comes first
    (``Company - Role``, ``Company | Role``, ``Company, Role``). A trailing date is kept.
    """
    records: list[PriorApplication] = []
    errors: list[str] = []
    for number, raw in enumerate(text.splitlines(), start=1):
        line = raw.strip().lstrip("-*• ").strip()
        if not line or line.startswith("#"):
            continue
        when = ""
        match = _DATE_TAIL.search(line)
        if match:
            when, line = match.group(1), line[: match.start()].strip()
        at = _AT.match(line)
        if at:
            result = _record(at.group("company"), at.group("title"), when, "", "", number)
        else:
            parts = [p for p in _SPLIT.split(line, maxsplit=1) if p.strip()]
            if len(parts) < 2:
                errors.append(f"line {number}: write 'Company - Role' or 'Role at Company'")
                continue
            result = _record(parts[0], parts[1], when, "", "", number)
        if isinstance(result, str):
            errors.append(result)
        else:
            records.append(result)
    return HistoryParseResult(records, errors)


def _bfs(start: LifecycleState, goal: LifecycleState) -> list[LifecycleState] | None:
    """Shortest allowed path ``start -> goal`` (excluding ``start``), deterministic."""
    if start is goal:
        return []
    parents: dict[LifecycleState, LifecycleState] = {}
    queue: deque[LifecycleState] = deque([start])
    seen = {start}
    while queue:
        state = queue.popleft()
        for nxt in sorted(LIFECYCLE_TRANSITIONS[state], key=_ORDER.__getitem__):
            if nxt in seen or (nxt in _AVOID and nxt is not goal):
                continue
            parents[nxt] = state
            if nxt is goal:
                path = [nxt]
                while path[-1] in parents and parents[path[-1]] is not start:
                    path.append(parents[path[-1]])
                return list(reversed(path))
            seen.add(nxt)
            queue.append(nxt)
    return None


def lifecycle_path(current: LifecycleState, target: LifecycleState) -> list[LifecycleState]:
    """The allowed moves that take an opportunity from ``current`` to ``target`` through
    ``submitted`` (E2). Empty when it is already there or would have to move backwards."""
    if current in POST_SUBMIT_STATES:
        if target is LifecycleState.SUBMITTED:
            return []
        return _bfs(current, target) or []
    to_submit = _bfs(current, LifecycleState.SUBMITTED)
    if to_submit is None:
        return []
    if target is LifecycleState.SUBMITTED:
        return to_submit
    onward = _bfs(LifecycleState.SUBMITTED, target)
    return to_submit + (onward or [])


def _source_id(record: PriorApplication) -> str:
    key = "|".join(
        (
            normalize_company(record.company),
            normalize_title(record.title),
            record.applied_on.isoformat() if record.applied_on else "",
        )
    )
    return hashlib.sha256(key.encode("utf-8")).hexdigest()[:20]


async def import_prior_history(
    store: OpportunityStore,
    member_id: str,
    records: Iterable[PriorApplication],
    *,
    now: datetime,
) -> ImportReport:
    """Store prior applications so screening never re-applies to them (ON10, A8).

    Re-importing the same list is harmless: records merge into their opportunities and
    no lifecycle step is repeated.
    """
    report = ImportReport()
    actor = f"member:{member_id}"
    for record in records:
        extras = {PRIOR_APPLIED_AT: record.applied_on.isoformat()} if record.applied_on else {}
        posting = JobPosting(
            title=record.title,
            company=record.company,
            apply_route=ApplyRoute(
                kind=ApplyRouteKind.UNKNOWN, url=record.url, portal=detect_portal(record.url)
            ),
            source_refs=[
                SourceRef(
                    source=SourceKind.PRIOR_HISTORY,
                    source_job_id=_source_id(record),
                    url=record.url,
                    seen_at=now,
                )
            ],
            extras=extras,
        )
        result = await store.upsert_posting(member_id, posting)
        opp = result.opportunity
        path = lifecycle_path(opp.state, record.status)
        # The real application date, so applied_at and the event times are not the
        # import time (ON10, A8 cooldown); midnight UTC of that day.
        applied_at = (
            datetime.combine(record.applied_on, time(0, 0), tzinfo=UTC)
            if record.applied_on
            else None
        )
        for state in path:
            await store.transition(
                member_id, opp.id, state, reason=REASON, actor=actor, at=applied_at
            )
        if result.created:
            report.created += 1
        elif path:
            report.merged += 1
        else:
            report.unchanged += 1
    return report
