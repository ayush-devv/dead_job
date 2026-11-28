"""Contract tests for the engine MCP tools (ADR-0005, ADR-0007, S3, SEC1, TM9)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from pydantic import BaseModel, ValidationError

from snoozehire.contracts.policy import SideEffectKind
from snoozehire.contracts.resume import ScreeningQuestion
from snoozehire.contracts.tools import (
    TOOL_SPECS,
    ActAction,
    ActInput,
    FillOtpInput,
    FillOtpOutput,
    FillOtpStatus,
    JobTokenClaims,
    LookupAnswerOutput,
    ObserveInput,
    SendEmailInput,
    SnapshotNode,
    ToolContext,
    ToolHandler,
    ToolName,
    UploadArtifact,
)


def test_every_tool_has_a_spec() -> None:
    assert set(TOOL_SPECS) == set(ToolName)
    for name, spec in TOOL_SPECS.items():
        assert spec.name is name
        assert issubclass(spec.input_model, BaseModel)
        assert issubclass(spec.output_model, BaseModel)


def test_side_effect_tools_are_marked() -> None:
    assert TOOL_SPECS[ToolName.SUBMIT_APPLICATION].side_effect is SideEffectKind.SUBMIT_APPLICATION
    assert TOOL_SPECS[ToolName.SEND_EMAIL].side_effect is SideEffectKind.SEND_EMAIL
    assert TOOL_SPECS[ToolName.OBSERVE].side_effect is None


def test_inputs_forbid_extra_fields() -> None:
    with pytest.raises(ValidationError):
        ObserveInput.model_validate({"max_nodes": 10, "javascript": "alert(1)"})
    with pytest.raises(ValidationError):
        ActInput.model_validate({"target": "e1", "action": "press", "value": "Enter"})


def test_act_argument_rules() -> None:
    ActInput(target="e1", action=ActAction.TYPE, value="Asha Test")
    ActInput(target="e1", action=ActAction.UPLOAD, artifact=UploadArtifact.RESUME)
    with pytest.raises(ValidationError, match="needs a value"):
        ActInput(target="e1", action=ActAction.TYPE)
    with pytest.raises(ValidationError, match="takes no value"):
        ActInput(target="e1", action=ActAction.CLICK, value="x")
    with pytest.raises(ValidationError, match="artifact"):
        ActInput(target="e1", action=ActAction.UPLOAD)
    with pytest.raises(ValidationError):
        ActInput.model_validate({"target": "e1", "action": "upload", "artifact": "/etc/passwd"})


def test_otp_and_secret_outputs_never_carry_codes() -> None:
    assert "code" not in FillOtpOutput.model_fields
    with pytest.raises(ValidationError):
        FillOtpOutput.model_validate({"status": "filled", "reads_used": 1, "code": "123456"})
    with pytest.raises(ValidationError):
        FillOtpOutput(status=FillOtpStatus.FILLED, reads_used=3)
    with pytest.raises(ValidationError, match="target"):
        FillOtpInput()


def test_lookup_answer_consistency() -> None:
    with pytest.raises(ValidationError):
        LookupAnswerOutput(found=True)
    assert not LookupAnswerOutput(found=False).found


def test_send_email_limits() -> None:
    with pytest.raises(ValidationError):
        SendEmailInput(contact_id="c-1", subject="x" * 201, body="hi")
    with pytest.raises(ValidationError):
        SendEmailInput(contact_id="../c", subject="hi", body="hi")


def test_snapshot_refs() -> None:
    SnapshotNode(ref="e12", role="button", name="Next")
    with pytest.raises(ValidationError):
        SnapshotNode(ref="button#submit", role="button")


class TestJobToken:
    def _claims(self, **extra: object) -> JobTokenClaims:
        now = datetime(2026, 11, 29, 22, 0, tzinfo=UTC)
        data: dict[str, object] = {
            "token_id": "tok-1",
            "member_id": "asha",
            "opportunity_id": "opp-1",
            "tools": frozenset({ToolName.OBSERVE, ToolName.ACT}),
            "issued_at": now,
            "expires_at": now + timedelta(minutes=30),
        }
        data.update(extra)
        return JobTokenClaims.model_validate(data)

    def test_allows_only_granted_tools_until_expiry(self) -> None:
        claims = self._claims()
        during = datetime(2026, 11, 29, 22, 10, tzinfo=UTC)
        after = datetime(2026, 11, 29, 22, 31, tzinfo=UTC)
        assert claims.allows(ToolName.ACT, during)
        assert not claims.allows(ToolName.SUBMIT_APPLICATION, during)
        assert not claims.allows(ToolName.ACT, after)
        assert claims.is_expired(after)

    def test_expiry_must_follow_issue(self) -> None:
        now = datetime(2026, 11, 29, 22, 0, tzinfo=UTC)
        with pytest.raises(ValidationError):
            self._claims(issued_at=now, expires_at=now)

    def test_claims_are_frozen(self) -> None:
        claims = self._claims()
        with pytest.raises(ValidationError):
            claims.member_id = "bina"  # type: ignore[misc]


async def test_handler_protocol_accepts_typed_handlers() -> None:
    class EchoQuestion:
        async def __call__(self, ctx: ToolContext, args: ObserveInput, /) -> LookupAnswerOutput:
            del ctx, args
            return LookupAnswerOutput(found=False)

    handler: ToolHandler[ObserveInput, LookupAnswerOutput] = EchoQuestion()
    now = datetime.now(UTC)
    ctx = ToolContext(
        claims=JobTokenClaims(
            token_id="t",
            member_id="asha",
            tools=frozenset(),
            issued_at=now,
            expires_at=now + timedelta(minutes=1),
        )
    )
    result = await handler(ctx, ObserveInput())
    assert not result.found
    assert ScreeningQuestion(text="Why us?").field_type.value == "text"
