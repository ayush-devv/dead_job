"""Contract tests for the config schema: locked defaults and clear validation (G1, G2)."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
import yaml
from pydantic import ValidationError

from snoozehire.contracts.config import (
    AutonomyConfig,
    CapsConfig,
    ConsoleConfig,
    LocationConfig,
    MailConfig,
    RemoteMode,
    RunMode,
    RunWindow,
    ScheduleConfig,
    SearchConfig,
    ServerConfig,
    SheetConfig,
    SnoozeHireConfig,
    UnknownLocationPolicy,
)
from snoozehire.contracts.driver import ModelTier
from snoozehire.contracts.policy import AutonomyAction


def test_locked_defaults() -> None:
    cfg = SnoozeHireConfig()
    assert cfg.caps.applications_per_day == 25  # S1
    assert cfg.caps.emails_per_day == 25  # S6
    assert cfg.caps.linkedin_actions_per_day == 220  # S1, sizing §1
    assert cfg.caps.bounce_pause_rate == 0.05  # S6
    assert cfg.caps.reapply_cooldown_days == 90  # A8
    assert cfg.caps.active_applications_per_company == 2  # A8
    assert cfg.caps.contacts_per_company == 2  # O7
    assert cfg.caps.follow_up_days == 5  # O5
    assert cfg.caps.ghosted_after_days == 21  # E2
    assert cfg.caps.otp_reads_per_form == 2  # BF4
    assert cfg.ats_loop.target_score == 90  # C5
    assert cfg.ats_loop.max_iterations == 3  # C5
    assert cfg.budgets.max_turns_known_portal == 15  # T7
    assert cfg.budgets.max_turns_unknown_portal == 40  # T7
    assert cfg.budgets.max_input_tokens_per_application == 3_000_000  # T7
    assert cfg.budgets.max_output_tokens_per_application == 25_000  # T7
    assert cfg.budgets.max_baseline_context_tokens == 40_000  # T7
    assert cfg.budgets.model_for_tier[ModelTier.CHEAP] == "haiku"  # T5
    assert cfg.locations.remote is RemoteMode.IN_COUNTRY  # LOC4
    assert cfg.locations.unknown_location is UnknownLocationPolicy.PARK  # LOC5
    assert cfg.locations.jd_languages == ["en"]  # LOC7
    assert cfg.screening.min_stack_match == 0.5  # BF15
    assert cfg.evidence.trace_retention_days == 30  # PV6
    assert cfg.telemetry is False  # PV1
    assert cfg.console.mode is RunMode.LAPTOP


def test_autonomy_defaults() -> None:
    autonomy = AutonomyConfig()
    assert autonomy.allows(AutonomyAction.SUBMIT)  # Q3 fully automatic
    assert autonomy.allows(AutonomyAction.OTP)
    assert autonomy.allows(AutonomyAction.OUTREACH_SEND)
    assert autonomy.allows(AutonomyAction.ACCOUNT_CREATION)  # B3, on by default (30 Nov 2026)
    assert autonomy.allows(AutonomyAction.PORTAL_SIGN_IN)  # B5, on by default (30 Nov 2026)
    off = AutonomyConfig(account_creation=False, portal_sign_in=False)
    assert not off.allows(AutonomyAction.ACCOUNT_CREATION)  # each switch can be turned off
    assert not off.allows(AutonomyAction.PORTAL_SIGN_IN)
    for action in AutonomyAction:
        autonomy.allows(action)


def test_unknown_keys_are_errors() -> None:
    with pytest.raises(ValidationError, match="caps_typo"):
        SnoozeHireConfig.model_validate({"caps_typo": {}})
    with pytest.raises(ValidationError):
        SnoozeHireConfig.model_validate({"caps": {"applications_per_dya": 3}})


def test_yaml_round_trip() -> None:
    cfg = SnoozeHireConfig(
        member_id="asha",
        searches=[SearchConfig(name="backend-pune", keywords=["backend engineer"], pages=3)],
        locations=LocationConfig(cities=["Pune"], countries=["in"]),
        run_window=RunWindow.model_validate(
            {"start": "22:00", "end": "05:30", "timezone": "Asia/Kolkata"}
        ),
    )
    text = yaml.safe_dump(cfg.model_dump(mode="json"))  # pyright: ignore[reportUnknownMemberType]
    again = SnoozeHireConfig.model_validate(yaml.safe_load(text))
    assert again == cfg
    assert again.locations.countries == ["IN"]


def test_unquoted_yaml_time_has_a_clear_error() -> None:
    data = yaml.safe_load("start: 22:00\nend: '05:00'\n")
    with pytest.raises(ValidationError, match="quoted"):
        RunWindow.model_validate(data)


def test_bad_values_are_rejected() -> None:
    with pytest.raises(ValidationError, match="time zone"):
        SnoozeHireConfig(timezone="Mars/Olympus")
    with pytest.raises(ValidationError):
        LocationConfig(countries=["India"])
    with pytest.raises(ValidationError):
        CapsConfig(otp_reads_per_form=3)
    with pytest.raises(ValidationError):
        CapsConfig(email_spacing_seconds_min=100, email_spacing_seconds_max=50)
    with pytest.raises(ValidationError, match="cron"):
        ScheduleConfig(apply="every night")
    with pytest.raises(ValidationError, match="keywords or companies"):
        SearchConfig(name="empty")
    with pytest.raises(ValidationError, match="unique"):
        SnoozeHireConfig(
            searches=[
                SearchConfig(name="a", keywords=["x"]),
                SearchConfig(name="a", keywords=["y"]),
            ]
        )
    with pytest.raises(ValidationError, match="newer"):
        SnoozeHireConfig(schema_version=99)


def test_conditional_requirements() -> None:
    with pytest.raises(ValidationError, match=r"mail\.address"):
        MailConfig(enabled=True)
    with pytest.raises(ValidationError, match="google_sheet_id"):
        SheetConfig(sync_enabled=True)
    with pytest.raises(ValidationError, match="localhost"):
        ConsoleConfig(mode=RunMode.LAPTOP, host="0.0.0.0")  # noqa: S104 - asserting it is refused
    assert ConsoleConfig(mode=RunMode.SERVER, host="0.0.0.0").host == "0.0.0.0"  # noqa: S104


class TestRunWindow:
    def _window(self, start: str, end: str, days: list[int] | None = None) -> RunWindow:
        data: dict[str, object] = {"start": start, "end": end, "timezone": "Asia/Kolkata"}
        if days is not None:
            data["days"] = days
        return RunWindow.model_validate(data)

    def test_overnight_window(self) -> None:
        window = self._window("22:00", "06:00")
        # 23:00 IST on a Monday = 17:30 UTC
        assert window.contains(datetime(2026, 11, 30, 17, 30, tzinfo=UTC))
        # 03:00 IST Tuesday = 21:30 UTC Monday
        assert window.contains(datetime(2026, 11, 30, 21, 30, tzinfo=UTC))
        # 12:00 IST = 06:30 UTC
        assert not window.contains(datetime(2026, 11, 30, 6, 30, tzinfo=UTC))

    def test_overnight_window_belongs_to_its_start_day(self) -> None:
        mondays_only = self._window("22:00", "06:00", days=[0])
        # Tuesday 03:00 IST is inside Monday's window.
        assert mondays_only.contains(datetime(2026, 11, 30, 21, 30, tzinfo=UTC))
        # Monday 03:00 IST belongs to Sunday's window, which is not enabled.
        assert not mondays_only.contains(datetime(2026, 11, 29, 21, 30, tzinfo=UTC))

    def test_daytime_window_and_full_day(self) -> None:
        day = self._window("09:00", "17:00")
        assert day.contains(datetime(2026, 11, 30, 5, 0, tzinfo=UTC))  # 10:30 IST
        assert not day.contains(datetime(2026, 11, 30, 13, 0, tzinfo=UTC))  # 18:30 IST
        assert self._window("00:00", "00:00").contains(datetime(2026, 11, 30, 13, 0, tzinfo=UTC))

    def test_naive_datetime_is_refused(self) -> None:
        with pytest.raises(ValueError, match="aware"):
            self._window("22:00", "06:00").contains(datetime(2026, 11, 30, 23, 0))

    def test_days_validation(self) -> None:
        with pytest.raises(ValidationError):
            self._window("22:00", "06:00", days=[7])


def test_server_config_defaults_and_unique_members() -> None:
    server = ServerConfig()
    assert server.server_concurrency == 3  # TM7
    assert server.per_member_linkedin_concurrency == 1  # S1
    with pytest.raises(ValidationError, match="unique"):
        ServerConfig.model_validate(
            {"members": [{"id": "asha", "display_name": "A"}, {"id": "asha", "display_name": "B"}]}
        )
