"""Contract tests for connectors: mail, OTP, notifications, sheet, secrets (X3, B4, SEC1, E7)."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
from pydantic import SecretStr, ValidationError

from snoozehire.contracts.connectors import (
    SHEET_COLUMNS,
    InboxChannel,
    InboxEvent,
    MailConnector,
    MessageClass,
    Notification,
    NotificationKind,
    Notifier,
    OtpRequest,
    OtpResult,
    OutgoingEmail,
    SecretRef,
    SecretStore,
    SheetRow,
    SheetSync,
    deterministic_message_id,
)
from snoozehire.contracts.jobs import LifecycleState
from snoozehire.contracts.policy import IdempotencyKey

NOW = datetime(2026, 11, 29, 22, 0, tzinfo=UTC)


def test_otp_request_is_scoped() -> None:
    request = OtpRequest(
        member_id="asha", opportunity_id="opp-1", sender_domains=["acme.example"], requested_at=NOW
    )
    assert request.max_reads == 2
    with pytest.raises(ValidationError):
        OtpRequest(
            member_id="asha",
            opportunity_id="opp-1",
            sender_domains=["acme.example"],
            requested_at=NOW,
            max_reads=3,
        )
    with pytest.raises(ValidationError):
        OtpRequest(member_id="asha", opportunity_id="opp-1", sender_domains=[], requested_at=NOW)


def test_otp_code_is_masked() -> None:
    result = OtpResult(found=True, code=SecretStr("482913"), reads_used=1)
    assert "482913" not in repr(result)
    assert "482913" not in result.model_dump_json()
    assert result.code is not None
    assert result.code.get_secret_value() == "482913"
    with pytest.raises(ValidationError):
        OtpResult(found=True, reads_used=1)


def test_message_id_is_deterministic_per_key() -> None:
    key = IdempotencyKey.for_email("asha", "contact-1", "default", 0)
    first = deterministic_message_id(key, "Example.com")
    again = deterministic_message_id(key, "example.com")
    follow = deterministic_message_id(
        IdempotencyKey.for_email("asha", "contact-1", "default", 1), "example.com"
    )
    assert first == again
    assert first != follow
    assert first.startswith("<")
    assert first.endswith("@example.com>")
    email = OutgoingEmail(
        member_id="asha",
        to="hiring.manager@example.com",
        subject="Backend Engineer II",
        body_text="Hello",
        message_id=first,
        idempotency_key=key,
    )
    assert email.message_id == first


def test_secret_ref_names_are_safe() -> None:
    ref = SecretRef(member_id="asha", name="portal/jobs.example.com/password")
    assert ref.uri == "vault://asha/portal/jobs.example.com/password"
    with pytest.raises(ValidationError):
        SecretRef(member_id="asha", name="../other-member/claude/token")
    with pytest.raises(ValidationError):
        SecretRef(member_id="asha", name="Mail Password")


def test_inbox_event_dedup_key_required() -> None:
    event = InboxEvent(
        member_id="asha",
        channel=InboxChannel.EMAIL,
        external_id="<abc@example.com>",
        sender="recruiter@example.com",
        received_at=NOW,
        classification=MessageClass.INTERVIEW,
        suggested_state=LifecycleState.INTERVIEW,
    )
    assert event.classification is MessageClass.INTERVIEW
    with pytest.raises(ValidationError):
        InboxEvent(
            member_id="asha",
            channel=InboxChannel.EMAIL,
            external_id="",
            sender="x@example.com",
            received_at=NOW,
        )


def test_notification_limits() -> None:
    Notification(member_id="asha", kind=NotificationKind.OFFER, title="Offer from Acme")
    with pytest.raises(ValidationError):
        Notification(member_id="asha", kind=NotificationKind.OFFER, title="")


def test_sheet_columns_follow_the_row_model() -> None:
    assert SHEET_COLUMNS[0] == "opportunity_id"
    assert {"status", "company", "role", "resume_version", "ats_score", "next_action"} <= set(
        SHEET_COLUMNS
    )
    row = SheetRow(
        opportunity_id="opp-1", status=LifecycleState.SUBMITTED, company="Acme", role="SDE"
    )
    assert tuple(row.model_dump()) == SHEET_COLUMNS


def test_protocols_are_runtime_checkable() -> None:
    for proto in (MailConnector, Notifier, SheetSync, SecretStore):
        assert not isinstance(object(), proto)
