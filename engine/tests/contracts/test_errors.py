"""Contract tests for shared errors (stable codes, park info, no secrets)."""

from __future__ import annotations

from snoozehire.contracts.errors import (
    AdapterError,
    AutonomyDisabled,
    Blocked,
    BudgetExceeded,
    ConfigError,
    DomainNotAllowed,
    FailureKind,
    GateRefusalCode,
    GateRefused,
    InvalidTransition,
    Parked,
    PolicyRefused,
    SnoozeHireError,
)
from snoozehire.contracts.jobs import LifecycleState, ParkReason
from snoozehire.contracts.policy import AutonomyAction, BudgetKind, PolicyRefusal


def test_parked_carries_park_info() -> None:
    err = Parked(ParkReason.NEEDS_ANSWER, "visa question", action="answer it", step="fill")
    info = err.info
    assert info.reason is ParkReason.NEEDS_ANSWER
    assert info.step == "fill"
    assert err.code == "parked"


def test_blocked_defaults_to_bot_wall_and_is_parked() -> None:
    err = Blocked(detail="403 slider")
    assert isinstance(err, Parked)
    assert err.reason is ParkReason.BOT_WALL
    assert Blocked(ParkReason.CAPTCHA).reason is ParkReason.CAPTCHA


def test_messages_and_codes() -> None:
    exceeded = BudgetExceeded(BudgetKind.APPLICATIONS_PER_DAY, limit=25, used=25)
    assert "applications_per_day" in str(exceeded)
    assert exceeded.code == "budget_exceeded"
    assert "submit" in str(AutonomyDisabled(AutonomyAction.SUBMIT))
    assert InvalidTransition(LifecycleState.DISCOVERED, LifecycleState.SUBMITTED).target is (
        LifecycleState.SUBMITTED
    )
    assert PolicyRefused(PolicyRefusal.DRY_RUN).refusal is PolicyRefusal.DRY_RUN
    assert AdapterError("greenhouse", FailureKind.RETRIABLE, "503").kind is FailureKind.RETRIABLE
    assert ConfigError("bad", ["caps.applications_per_day: must be >= 0"]).issues


def test_domain_not_allowed_is_a_gate_refusal() -> None:
    err = DomainNotAllowed("evil.example", typing=True)
    assert isinstance(err, GateRefused)
    assert err.refusal is GateRefusalCode.OFF_DOMAIN_TYPING
    assert DomainNotAllowed("evil.example").refusal is GateRefusalCode.OFF_DOMAIN_NAVIGATION


def test_every_error_has_a_unique_code() -> None:
    def walk(cls: type[SnoozeHireError]) -> list[type[SnoozeHireError]]:
        found = [cls]
        for sub in cls.__subclasses__():
            found.extend(walk(sub))
        return found

    classes = [c for c in walk(SnoozeHireError) if c.__module__ == "snoozehire.contracts.errors"]
    codes = [c.code for c in classes]
    assert len(codes) == len(set(codes)), codes
