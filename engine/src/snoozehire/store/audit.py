"""Append-only audit log (PR-6, H5, SEC4) with secret redaction (SEC1).

:class:`SqlAuditSink` implements :class:`~snoozehire.contracts.policy.AuditSink`. It has
no update or delete path; only the per-member data deletion (PV4) removes rows.
Detail keys that look like secrets are replaced before anything is written, as a
backstop for callers that forget the rule (SEC1).
"""

from __future__ import annotations

import re
from typing import cast

from pydantic import JsonValue
from sqlalchemy import select

from snoozehire.contracts.policy import AuditEvent

from .db import Database
from .models import AuditLogRow

__all__ = ["REDACTED", "SqlAuditSink", "redact"]

REDACTED = "[redacted]"
_SECRET_WORDS = frozenset(
    {
        "password",
        "passwd",
        "passphrase",
        "pwd",
        "secret",
        "token",
        "otp",
        "apikey",
        "credential",
        "credentials",
        "cookie",
        "cookies",
        "authorization",
        "bearer",
        "dek",
        "kek",
    }
)
_SPLIT = re.compile(r"[^a-z0-9]+")


def _is_secret_key(key: str) -> bool:
    words = [w for w in _SPLIT.split(key.lower()) if w]
    joined = "".join(words)
    return any(w in _SECRET_WORDS for w in words) or "apikey" in joined or "privatekey" in joined


def redact(details: dict[str, JsonValue]) -> dict[str, JsonValue]:
    """Return ``details`` with every secret-looking key's value replaced (SEC1).

    A key is secret-looking when one of its words is e.g. ``password``, ``token`` or
    ``otp`` (``claude_token``, ``otp-code``); counters such as ``input_tokens`` stay."""
    out: dict[str, JsonValue] = {}
    for key, value in details.items():
        if _is_secret_key(key):
            out[key] = REDACTED
        elif isinstance(value, dict):
            out[key] = redact(cast("dict[str, JsonValue]", value))
        elif isinstance(value, list):
            out[key] = [
                redact(cast("dict[str, JsonValue]", v)) if isinstance(v, dict) else v
                for v in cast("list[JsonValue]", value)
            ]
        else:
            out[key] = value
    return out


def _to_event(row: AuditLogRow) -> AuditEvent:
    return AuditEvent(
        member_id=row.member_id,
        actor=row.actor,
        action=row.action,
        target=row.target,
        outcome=row.outcome,
        reason=row.reason,
        details=row.details,
        at=row.at,
    )


class SqlAuditSink:
    """An :class:`~snoozehire.contracts.policy.AuditSink` backed by ``audit_log``."""

    def __init__(self, db: Database) -> None:
        self._db = db

    async def record(self, event: AuditEvent) -> None:
        """Append ``event`` (secret-looking detail keys are redacted)."""
        async with self._db.transaction() as session:
            session.add(
                AuditLogRow(
                    member_id=event.member_id,
                    actor=event.actor,
                    action=event.action,
                    target=event.target,
                    outcome=event.outcome,
                    reason=event.reason,
                    details=redact(event.details),
                    at=event.at,
                )
            )

    async def list_for_member(
        self, member_id: str, *, action: str | None = None, limit: int = 200
    ) -> list[AuditEvent]:
        """The member's events, newest first. Global events are not included (TM6)."""
        stmt = select(AuditLogRow).where(AuditLogRow.member_id == member_id)
        if action is not None:
            stmt = stmt.where(AuditLogRow.action == action)
        stmt = stmt.order_by(AuditLogRow.id.desc()).limit(max(1, min(limit, 5000)))
        async with self._db.session() as session:
            return [_to_event(r) for r in (await session.execute(stmt)).scalars()]

    async def list_global(self, *, limit: int = 200) -> list[AuditEvent]:
        """Events without a member (global kill switch, admin actions), newest first."""
        stmt = (
            select(AuditLogRow)
            .where(AuditLogRow.member_id.is_(None))
            .order_by(AuditLogRow.id.desc())
            .limit(max(1, min(limit, 5000)))
        )
        async with self._db.session() as session:
            return [_to_event(r) for r in (await session.execute(stmt)).scalars()]
