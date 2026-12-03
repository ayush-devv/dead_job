"""Auto-pause triggers (H7, S6, S7, R4, T4, TM3)."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from snoozehire.config import StaticConfigProvider
from snoozehire.contracts.config import CapsConfig, SnoozeHireConfig
from snoozehire.contracts.connectors import NotificationKind
from snoozehire.contracts.errors import AccountHealthWarning, ModulePaused
from snoozehire.contracts.policy import ModuleName, PauseReason
from snoozehire.policy import AutoPause, SqlPolicyService
from snoozehire.spine.apply import TIER2_ADAPTER
from snoozehire.store.db import Database
from tests.core.conftest import MutableClock
from tests.core.test_policy import ASHA, RecordingNotifier, linkedin_action, submit

M = ModuleName


@pytest.fixture
def configs() -> StaticConfigProvider:
    caps = CapsConfig(bounce_pause_rate=0.05, adapter_failures_before_pause=3)
    return StaticConfigProvider(
        [SnoozeHireConfig(member_id=ASHA, timezone="Asia/Kolkata", caps=caps)]
    )


@pytest.fixture
def notifier() -> RecordingNotifier:
    return RecordingNotifier()


@pytest.fixture
def policy(
    db: Database, configs: StaticConfigProvider, clock: MutableClock, notifier: RecordingNotifier
) -> SqlPolicyService:
    return SqlPolicyService(db, configs, clock=clock, notifier=notifier)


@pytest.fixture
def auto(
    policy: SqlPolicyService, db: Database, configs: StaticConfigProvider, clock: MutableClock
) -> AutoPause:
    return AutoPause(policy, db, configs, clock=clock, min_sends_for_rate=20)


async def test_linkedin_warning_pauses_every_linkedin_module(
    auto: AutoPause, policy: SqlPolicyService, notifier: RecordingNotifier
) -> None:
    """S7: pause every module using the account, notify, never work around it."""
    paused = await auto.on_account_warning(
        ASHA, AccountHealthWarning("linkedin", "unusual activity")
    )
    assert set(paused) == {M.APPLY, M.DISCOVERY, M.COLLECTOR, M.INBOX}
    for module in paused:
        assert await policy.paused_reason(ASHA, module) is PauseReason.LINKEDIN_WARNING
    assert await policy.paused_reason(ASHA, M.OUTREACH) is None
    with pytest.raises(ModulePaused):
        await policy.authorize(linkedin_action(M.INBOX))
    assert {n.kind for n in notifier.sent} == {NotificationKind.PAUSED}
    assert "unusual activity" in notifier.sent[0].body


async def test_other_sources_pause_apply_and_discovery(auto: AutoPause) -> None:
    assert set(await auto.account_warning(ASHA, "naukri")) == {M.APPLY, M.DISCOVERY}


async def test_bounce_rate_above_threshold_pauses_outreach(
    auto: AutoPause, policy: SqlPolicyService
) -> None:
    """S6: 1 bounce in 20 sends is 5% (not above); a second bounce pauses outreach."""
    for _ in range(20):
        await auto.record_email_sent(ASHA)
    assert not await auto.record_bounce(ASHA)
    assert await policy.paused_reason(ASHA, M.OUTREACH) is None
    assert await auto.record_bounce(ASHA)
    assert await policy.paused_reason(ASHA, M.OUTREACH) is PauseReason.BOUNCE_THRESHOLD
    assert await auto.bounce_counts(ASHA) == (20, 2)


async def test_bounce_window_forgets_old_days(auto: AutoPause, clock: MutableClock) -> None:
    for _ in range(5):
        await auto.record_email_sent(ASHA)
    clock.advance(days=8)
    await auto.record_email_sent(ASHA)
    assert await auto.bounce_counts(ASHA) == (1, 0)


async def test_repeated_adapter_failures_pause_apply(
    auto: AutoPause, policy: SqlPolicyService
) -> None:
    """R4 + H7: the adapter is marked degraded and apply pauses."""
    assert not await auto.record_adapter_result(ASHA, "greenhouse", ok=False, portal="greenhouse")
    assert not await auto.record_adapter_result(ASHA, "greenhouse", ok=True)
    assert not await auto.record_adapter_result(ASHA, "greenhouse", ok=False)
    assert not await auto.record_adapter_result(ASHA, "greenhouse", ok=False)
    assert await auto.adapter_status("greenhouse") == "ok"
    assert await auto.record_adapter_result(ASHA, "greenhouse", ok=False)
    assert await auto.adapter_status("greenhouse") == "degraded"
    assert await policy.paused_reason(ASHA, M.APPLY) is PauseReason.ADAPTER_FAILURES
    assert await auto.adapter_status("lever") == "unknown"
    # Apply paused (the last reports had no portal), and its known portal stays held
    # after the member resumes.
    assert await auto.degraded_portals() == {"greenhouse"}


async def test_a_failing_single_portal_adapter_holds_only_its_portal(
    auto: AutoPause, policy: SqlPolicyService, notifier: RecordingNotifier
) -> None:
    """R4 + H7 (4 December 2026): a known portal's jobs are held instead of all of apply,
    with one notification; a success lifts the hold."""
    for _ in range(4):
        assert not await auto.record_adapter_result(ASHA, "workday", ok=False, portal="workday")
    assert await policy.paused_reason(ASHA, M.APPLY) is None
    assert await auto.degraded_portals() == {"workday"}
    assert [n.title for n in notifier.sent] == [
        "SnoozeHire is holding workday jobs: workday keeps failing"
    ]
    await auto.record_adapter_result(ASHA, "workday", ok=True, portal="workday")
    assert await auto.degraded_portals() == frozenset()


async def test_a_failing_tier2_adapter_still_pauses_apply(
    auto: AutoPause, policy: SqlPolicyService
) -> None:
    """The tier-2 adapter serves many portals, so holding one would not stop it."""
    for _ in range(2):
        assert not await auto.record_adapter_result(ASHA, TIER2_ADAPTER, ok=False, portal="icims")
    assert await auto.record_adapter_result(ASHA, TIER2_ADAPTER, ok=False, portal="icims")
    assert await policy.paused_reason(ASHA, M.APPLY) is PauseReason.ADAPTER_FAILURES
    assert await auto.degraded_portals() == frozenset()


async def test_budget_stop_lifts_at_local_midnight(
    auto: AutoPause, policy: SqlPolicyService, clock: MutableClock
) -> None:
    await auto.budget_stop(ASHA, M.APPLY, "run used 3M input tokens")
    with pytest.raises(ModulePaused):
        await policy.authorize(submit("opp-1"))
    clock.now = datetime(2026, 11, 30, 18, 29, tzinfo=UTC)  # 23:59 IST
    assert await policy.paused_reason(ASHA, M.APPLY) is PauseReason.BUDGET_STOP
    clock.now = datetime(2026, 11, 30, 18, 31, tzinfo=UTC)  # 00:01 IST
    assert await policy.paused_reason(ASHA, M.APPLY) is None


async def test_invalid_token_pauses_everything(
    auto: AutoPause, policy: SqlPolicyService, notifier: RecordingNotifier
) -> None:
    """TM3: an expired token pauses every module and alerts the member."""
    await auto.token_invalid(ASHA)
    for module in M:
        assert await policy.paused_reason(ASHA, module) is PauseReason.TOKEN_INVALID
    assert notifier.sent[-1].kind is NotificationKind.TOKEN_INVALID
    assert "token" in notifier.sent[-1].body
