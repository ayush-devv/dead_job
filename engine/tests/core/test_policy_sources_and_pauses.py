"""Per-source daily budgets (S1) and pause notifications per pause episode (H7, E6)."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from snoozehire.config import StaticConfigProvider
from snoozehire.contracts.config import CapsConfig, SnoozeHireConfig
from snoozehire.contracts.connectors import Notification, NotifyResult
from snoozehire.contracts.policy import BudgetCharge, BudgetKind, ModuleName, PauseReason
from snoozehire.policy import AutoPause, SqlPolicyService, limit_for
from snoozehire.store.db import Database
from tests.core.conftest import MutableClock

ASHA = "asha"
M = ModuleName
SOURCE = BudgetKind.SOURCE_REQUESTS_PER_DAY


class OncePerKeyNotifier:
    """Like the email channel: a dedupe key becomes a permanent idempotency key, so a
    repeated key is refused and never delivered."""

    name = "once-per-key"

    def __init__(self) -> None:
        self.delivered: list[Notification] = []
        self.refused: list[Notification] = []
        self._keys: set[str] = set()

    async def notify(self, notification: Notification) -> NotifyResult:
        key = notification.dedupe_key or ""
        if key in self._keys:
            self.refused.append(notification)
            return NotifyResult(
                channel=self.name, delivered=False, detail="policy:idempotency_conflict"
            )
        self._keys.add(key)
        self.delivered.append(notification)
        return NotifyResult(channel=self.name, delivered=True)


@pytest.fixture
def configs() -> StaticConfigProvider:
    caps = CapsConfig(source_requests_per_day=2, source_request_limits={"ats_lever": 3})
    return StaticConfigProvider(
        [SnoozeHireConfig(member_id=ASHA, timezone="Asia/Kolkata", caps=caps)]
    )


@pytest.fixture
def notifier() -> OncePerKeyNotifier:
    return OncePerKeyNotifier()


@pytest.fixture
def policy(
    db: Database, configs: StaticConfigProvider, clock: MutableClock, notifier: OncePerKeyNotifier
) -> SqlPolicyService:
    return SqlPolicyService(db, configs, clock=clock, notifier=notifier)


def _req(source: str | None, amount: float = 1.0) -> list[BudgetCharge]:
    return [BudgetCharge(kind=SOURCE, amount=amount, subject=source)]


# --------------------------------------------------------------------------- S1 per source


def test_source_limits_come_from_the_named_source() -> None:
    config = SnoozeHireConfig(
        caps=CapsConfig(source_requests_per_day=5, source_request_limits={"jobspy_naukri": 1})
    )
    assert limit_for(config, SOURCE, subject="jobspy_naukri") == 1
    assert limit_for(config, SOURCE, subject="JobSpy_Indeed") == 5
    assert limit_for(config, SOURCE, subject="ats_ashby") == 200  # shipped default
    assert limit_for(config, SOURCE) == 5  # no subject: the per-source default


async def test_each_source_has_its_own_daily_counter(
    policy: SqlPolicyService, clock: MutableClock
) -> None:
    assert (await policy.charge(ASHA, M.DISCOVERY, _req("jobspy_naukri", 2))).allowed
    # The source name is normalised: a different spelling is the same counter.
    refused = await policy.charge(ASHA, M.DISCOVERY, _req(" JobSpy_Naukri "))
    assert not refused.allowed
    assert refused.refusal is not None
    assert refused.refusal.value == "cap_reached"
    assert (await policy.charge(ASHA, M.DISCOVERY, _req("jobspy_indeed", 2))).allowed
    assert (await policy.charge(ASHA, M.DISCOVERY, _req("ats_lever", 3))).allowed
    status = {
        (s.subject, s.used, s.limit) for s in await policy.budget_status(ASHA) if s.kind is SOURCE
    }
    assert status == {("jobspy_naukri", 2, 2), ("jobspy_indeed", 2, 2), ("ats_lever", 3, 3)}
    # 18:29 UTC is 23:59 in Kolkata: still today. 18:31 UTC is the member's next day.
    clock.now = datetime(2026, 11, 30, 18, 29, tzinfo=UTC)
    assert not (await policy.charge(ASHA, M.DISCOVERY, _req("jobspy_naukri"))).allowed
    clock.now = datetime(2026, 11, 30, 18, 31, tzinfo=UTC)
    assert (await policy.charge(ASHA, M.DISCOVERY, _req("jobspy_naukri", 2))).allowed


async def test_a_source_budget_needs_the_source_name(policy: SqlPolicyService) -> None:
    with pytest.raises(ValueError, match="needs a subject"):
        await policy.charge(ASHA, M.DISCOVERY, _req(None))


async def test_source_budget_respects_the_kill_switch_and_pauses(
    policy: SqlPolicyService,
) -> None:
    await policy.pause(ASHA, M.DISCOVERY, PauseReason.MANUAL)
    paused = await policy.charge(ASHA, M.DISCOVERY, _req("jobspy_naukri"))
    assert paused.refusal is not None
    assert paused.refusal.value == "paused"
    await policy.resume(ASHA, M.DISCOVERY)
    await policy.kill_switch.engage(member_id=None, reason="stop", actor="admin:ops")
    stopped = await policy.charge(ASHA, M.DISCOVERY, _req("jobspy_naukri"))
    assert stopped.refusal is not None
    assert stopped.refusal.value == "kill_switch"
    assert not [s for s in await policy.budget_status(ASHA) if s.kind is SOURCE and s.used]


# --------------------------------------------------------------------------- H7 episodes


async def test_a_pause_after_a_resume_is_notified_again(
    db: Database,
    configs: StaticConfigProvider,
    policy: SqlPolicyService,
    clock: MutableClock,
    notifier: OncePerKeyNotifier,
) -> None:
    """The probe of the review: the second bounce-threshold pause after a resume used
    to reuse the first key and was refused by the email channel."""
    auto = AutoPause(policy, db, configs, clock=clock, min_sends_for_rate=1)
    await auto.record_email_sent(ASHA)
    assert await auto.record_bounce(ASHA)
    assert len(notifier.delivered) == 1
    # Pausing again while the same pause is active is the same episode: deduplicated.
    clock.advance(minutes=5)
    assert await auto.record_bounce(ASHA)
    assert len(notifier.delivered) == 1
    assert len(notifier.refused) == 1
    # The member resumes; the next bounce spike is a new episode and is delivered.
    await policy.resume(ASHA, M.OUTREACH)
    clock.advance(hours=1)
    assert await auto.record_bounce(ASHA)
    assert len(notifier.delivered) == 2
    keys = [n.dedupe_key for n in notifier.delivered]
    assert keys[0] != keys[1]
    assert all(k and k.startswith(f"pause:{ASHA}:outreach:bounce_threshold:") for k in keys)


async def test_an_expired_pause_starts_a_new_episode(
    policy: SqlPolicyService, clock: MutableClock, notifier: OncePerKeyNotifier
) -> None:
    """A budget stop lifts itself at midnight but its row stays: tomorrow's budget stop
    must still reach the member."""
    tonight = datetime(2026, 11, 30, 18, 30, tzinfo=UTC)  # 00:00 IST
    await policy.pause(ASHA, M.APPLY, PauseReason.BUDGET_STOP, "run budget", until=tonight)
    clock.now = datetime(2026, 12, 1, 10, 0, tzinfo=UTC)
    assert await policy.paused_reason(ASHA, M.APPLY) is None
    tomorrow = datetime(2026, 12, 1, 18, 30, tzinfo=UTC)
    await policy.pause(ASHA, M.APPLY, PauseReason.BUDGET_STOP, "run budget", until=tomorrow)
    assert len(notifier.delivered) == 2
    assert not notifier.refused


async def test_a_new_reason_is_a_new_episode(
    policy: SqlPolicyService, clock: MutableClock, notifier: OncePerKeyNotifier
) -> None:
    await policy.pause(ASHA, M.APPLY, PauseReason.ADAPTER_FAILURES, "greenhouse")
    clock.advance(minutes=1)
    await policy.pause(ASHA, M.APPLY, PauseReason.LINKEDIN_WARNING, "restricted")
    clock.advance(minutes=1)
    await policy.pause(ASHA, M.APPLY, PauseReason.ADAPTER_FAILURES, "greenhouse again")
    assert len(notifier.delivered) == 3
    assert await policy.paused_reason(ASHA, M.APPLY) is PauseReason.ADAPTER_FAILURES
