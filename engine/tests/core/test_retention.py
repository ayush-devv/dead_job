"""PV3: other people's personal data (recruiter contacts, outreach messages, inbox events
and LinkedIn messages) is deleted past ``privacy.third_party_retention_days``, one member
at a time. Opt-outs and idempotency keys survive, so "never email twice" still holds."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy import Select, select
from typer.testing import CliRunner

from snoozehire.contracts.config import PrivacyConfig, SnoozeHireConfig
from snoozehire.contracts.policy import (
    IdempotencyKey,
    ModuleName,
    SideEffectKind,
    SideEffectRequest,
)
from snoozehire.mail.sent_log import JsonlSentLog, SentRecord, SentState
from snoozehire.store.audit import SqlAuditSink
from snoozehire.store.cli import app as store_app
from snoozehire.store.db import Database
from snoozehire.store.models import (
    ActionItemRow,
    AuditLogRow,
    AuthorizationRow,
    ContactRow,
    IdempotencyKeyRow,
    InboxEventRow,
    OutreachMessageRow,
    SuppressionRow,
)
from snoozehire.store.retention import prune_third_party_data

ASHA, BOB = "asha", "bob"
NOW = datetime(2026, 11, 30, 10, 0, tzinfo=UTC)
OLD = NOW - timedelta(days=200)
RECENT = NOW - timedelta(days=10)


def _contact(cid: str, member: str, at: datetime) -> ContactRow:
    return ContactRow(
        id=cid,
        member_id=member,
        email=f"{cid}@example.com",
        name="Riya Recruiter",
        company="Globex Labs",
        created_at=at,
        updated_at=at,
    )


def _message(n: int, member: str, contact: str | None, at: datetime) -> OutreachMessageRow:
    return OutreachMessageRow(
        member_id=member,
        contact_id=contact,
        campaign="default",
        message_id=f"<m{n}-{member}@snoozehire.example>",
        idempotency_key=f"send_email:{member}:{n:040d}",
        status="sent",
        subject="Backend Engineer II at Globex Labs",
        sent_at=at,
        created_at=at,
    )


def _event(eid: str, member: str, at: datetime) -> InboxEventRow:
    return InboxEventRow(
        id=eid,
        member_id=member,
        channel="email",
        external_id=f"<{eid}@mail.example>",
        received_at=at,
        data={"from": "recruiter@example.com"},
        created_at=at,
    )


def _grant(aid: str, at: datetime) -> AuthorizationRow:
    request = SideEffectRequest(
        kind=SideEffectKind.SEND_EMAIL,
        member_id=ASHA,
        module=ModuleName.OUTREACH,
        idempotency_key=IdempotencyKey.for_email(ASHA, aid, "default"),
        recipient="riya@example.com",
    )
    return AuthorizationRow(
        id=aid,
        member_id=ASHA,
        kind=request.kind.value,
        module=request.module.value,
        idempotency_key=request.idempotency_key.value if request.idempotency_key else None,
        request=request.model_dump(mode="json"),
        granted_at=at,
        outcome="done",
        completed_at=at,
    )


async def _seed(db: Database) -> None:
    async with db.transaction() as session:
        session.add_all(
            [
                _contact("c-old", ASHA, OLD),  # old, no recent mail: pruned
                _contact("c-kept", ASHA, OLD),  # old, but mailed recently: kept
                _contact("c-new", ASHA, RECENT),
                _contact("c-bob", BOB, OLD),  # another member: never touched (TM2)
            ]
        )
        await session.flush()
        session.add_all(
            [
                _message(1, ASHA, "c-old", OLD),
                _message(2, ASHA, "c-kept", RECENT),
                _message(3, BOB, "c-bob", OLD),
                _event("e-old", ASHA, OLD),
                _event("e-new", ASHA, RECENT),
                _event("e-bob", BOB, OLD),
                SuppressionRow(member_id=ASHA, address="optout@example.com", created_at=OLD),
                IdempotencyKeyRow(
                    key="send_email:asha:" + "0" * 40,
                    member_id=ASHA,
                    kind="send_email",
                    status="done",
                    authorization_id="a-old",
                    created_at=OLD,
                ),
                _grant("a-old", OLD),
                _grant("a-new", RECENT),
            ]
        )
        await session.flush()
        session.add_all(
            [
                ActionItemRow(
                    member_id=ASHA,
                    inbox_event_id="e-old",
                    kind="reply",
                    title="Reply to Riya",
                    created_at=RECENT,  # recent row, but its event is old: goes with it
                ),
                ActionItemRow(member_id=ASHA, kind="other", title="Old note", created_at=OLD),
                ActionItemRow(
                    member_id=ASHA,
                    inbox_event_id="e-new",
                    kind="reply",
                    title="Reply to Sam",
                    created_at=RECENT,
                ),
            ]
        )


async def _ids(db: Database, stmt: Select[str]) -> set[str]:
    async with db.session() as session:
        return set((await session.execute(stmt)).scalars())


async def test_prune_removes_only_old_third_party_data_of_one_member(db: Database) -> None:
    await _seed(db)
    report = await prune_third_party_data(
        db, ASHA, retention_days=180, now=NOW, audit=SqlAuditSink(db)
    )
    assert (report.contacts, report.outreach_messages, report.inbox_events) == (1, 1, 1)
    assert report.action_items == 2
    assert report.scrubbed_authorizations == 1
    assert report.cutoff == NOW - timedelta(days=180)

    assert await _ids(db, select(ContactRow.id)) == {"c-kept", "c-new", "c-bob"}
    assert await _ids(db, select(InboxEventRow.id)) == {"e-new", "e-bob"}
    assert await _ids(db, select(OutreachMessageRow.message_id)) == {
        "<m2-asha@snoozehire.example>",
        "<m3-bob@snoozehire.example>",
    }
    assert await _ids(db, select(ActionItemRow.title)) == {"Reply to Sam"}
    # Kept on purpose: the opt-out (O6) and the hashed idempotency key (R1).
    assert await _ids(db, select(SuppressionRow.address)) == {"optout@example.com"}
    assert await _ids(db, select(IdempotencyKeyRow.key)) == {"send_email:asha:" + "0" * 40}
    async with db.session() as session:
        grants = {
            r.id: r.request.get("recipient")
            for r in (await session.execute(select(AuthorizationRow))).scalars()
        }
        audit = (
            (
                await session.execute(
                    select(AuditLogRow).where(AuditLogRow.action == "retention.prune")
                )
            )
            .scalars()
            .one()
        )
    assert grants == {"a-old": None, "a-new": "riya@example.com"}
    # The audit row holds counts only, never the data itself.
    assert "riya" not in str(audit.details).lower()
    assert audit.details["contacts"] == 1

    again = await prune_third_party_data(db, ASHA, retention_days=180, now=NOW)
    assert again.total == 0


async def test_retention_must_be_at_least_a_day(db: Database) -> None:
    with pytest.raises(ValueError, match="retention_days"):
        await prune_third_party_data(db, ASHA, retention_days=0, now=NOW)


def test_retention_default_is_bounded() -> None:
    assert SnoozeHireConfig().privacy.third_party_retention_days == 180
    with pytest.raises(ValueError, match="third_party_retention_days"):
        PrivacyConfig(third_party_retention_days=0)


async def test_sent_log_forgets_old_addresses_but_keeps_pending(tmp_path: Path) -> None:
    log = JsonlSentLog(tmp_path / "mail" / "sent.jsonl")
    assert await log.prune(NOW) == 0  # no file yet
    old_sent = SentRecord(
        member_id=ASHA,
        message_id="<a@x>",
        idempotency_key="k1",
        to="riya@example.com",
        state=SentState.SENT,
        at=OLD,
    )
    old_pending = old_sent.model_copy(
        update={"message_id": "<b@x>", "idempotency_key": "k2", "state": SentState.PENDING}
    )
    recent = old_sent.model_copy(
        update={"message_id": "<c@x>", "idempotency_key": "k3", "at": RECENT}
    )
    for record in (old_sent, old_pending, recent):
        await log.put(record)
    assert await log.prune(NOW - timedelta(days=180)) == 1
    assert await log.get(ASHA, "<a@x>") is None
    assert await log.get(ASHA, "<b@x>") is not None  # it may have gone out: kept
    assert await log.get(ASHA, "<c@x>") is not None
    assert "riya@example.com" in (tmp_path / "mail" / "sent.jsonl").read_text()  # recent ones


def test_store_prune_command(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SNOOZEHIRE_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.delenv("SNOOZEHIRE_DATABASE_URL", raising=False)
    runner = CliRunner()
    # A laptop without a config file yet uses the defaults (180 days).
    default = runner.invoke(store_app, ["prune", "--member", "asha"])
    assert default.exit_code == 0, default.output
    assert "pruned 0 rows and 0 sent-log records" in default.output
    assert "older than 180 day(s)" in default.output
    custom = runner.invoke(store_app, ["prune", "--member", "asha", "--days", "30"])
    assert custom.exit_code == 0, custom.output
    assert "older than 30 day(s)" in custom.output
