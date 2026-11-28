"""Contract tests for the policy layer models (R1, H2, S1, T7)."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from snoozehire.contracts.policy import (
    BUDGET_SCOPES,
    BudgetCharge,
    BudgetKind,
    IdempotencyKey,
    KillSwitch,
    ModuleName,
    PolicyDecision,
    PolicyRefusal,
    PolicyService,
    SideEffectKind,
    SideEffectRequest,
)


class TestIdempotencyKey:
    def test_submit_key_is_deterministic(self) -> None:
        a = IdempotencyKey.for_submit("asha", "opp-1")
        b = IdempotencyKey.for_submit("asha", "opp-1")
        assert a == b
        assert a.value == b.value
        assert a.value.startswith("submit_application:asha:")
        assert str(a) == a.value

    def test_keys_differ_by_member_and_target(self) -> None:
        base = IdempotencyKey.for_submit("asha", "opp-1")
        assert base.value != IdempotencyKey.for_submit("asha", "opp-2").value
        assert base.value != IdempotencyKey.for_submit("bina", "opp-1").value

    def test_email_keys_distinguish_follow_up(self) -> None:
        first = IdempotencyKey.for_email("asha", "contact-1", "default", 0)
        follow = IdempotencyKey.for_email("asha", "contact-1", "default", 1)
        assert first.value != follow.value
        with pytest.raises(ValueError, match="sequence"):
            IdempotencyKey.for_email("asha", "contact-1", "default", -1)

    def test_account_key_ignores_host_case(self) -> None:
        a = IdempotencyKey.for_account("asha", "Jobs.Example.com")
        b = IdempotencyKey.for_account("asha", "jobs.example.com ")
        assert a.value == b.value

    def test_key_has_no_raw_parts(self) -> None:
        key = IdempotencyKey.for_email("asha", "contact-1", "spring-campaign", 0)
        assert "spring-campaign" not in key.value


class TestSideEffectRequest:
    def test_submit_requires_a_key(self) -> None:
        with pytest.raises(ValidationError, match="idempotency_key"):
            SideEffectRequest(
                kind=SideEffectKind.SUBMIT_APPLICATION, member_id="asha", module=ModuleName.APPLY
            )

    def test_key_must_match_kind_and_member(self) -> None:
        key = IdempotencyKey.for_submit("asha", "opp-1")
        with pytest.raises(ValidationError, match="kind"):
            SideEffectRequest(
                kind=SideEffectKind.SEND_EMAIL,
                member_id="asha",
                module=ModuleName.OUTREACH,
                idempotency_key=key,
            )
        with pytest.raises(ValidationError, match="member"):
            SideEffectRequest(
                kind=SideEffectKind.SUBMIT_APPLICATION,
                member_id="bina",
                module=ModuleName.APPLY,
                idempotency_key=key,
            )

    def test_linkedin_action_needs_no_key(self) -> None:
        request = SideEffectRequest(
            kind=SideEffectKind.LINKEDIN_ACTION,
            member_id="asha",
            module=ModuleName.DISCOVERY,
            charges=[BudgetCharge(kind=BudgetKind.LINKEDIN_ACTIONS_PER_DAY)],
        )
        assert request.charges[0].amount == 1.0


def test_every_budget_has_a_scope() -> None:
    assert set(BUDGET_SCOPES) == set(BudgetKind)


def test_decision_refusal_consistency() -> None:
    assert PolicyDecision(allowed=True).refusal is None
    assert PolicyDecision(allowed=False, refusal=PolicyRefusal.CAP_REACHED).refusal
    with pytest.raises(ValidationError):
        PolicyDecision(allowed=False)
    with pytest.raises(ValidationError):
        PolicyDecision(allowed=True, refusal=PolicyRefusal.KILL_SWITCH)


def test_charge_amount_must_be_positive() -> None:
    with pytest.raises(ValidationError):
        BudgetCharge(kind=BudgetKind.EMAILS_PER_DAY, amount=0)


def test_protocols_are_runtime_checkable() -> None:
    assert not isinstance(object(), PolicyService)
    assert not isinstance(object(), KillSwitch)
