"""The policy layer: exactly-once, caps, budgets, kill switch, pauses, autonomy
(R1, H2, H4, H6, H7, H10, S1, S6, T4, T7, A8, O6, PR-6)."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, time
from typing import Any

import pytest
from sqlalchemy import select

from snoozehire.config import StaticConfigProvider
from snoozehire.contracts.config import (
    AutonomyConfig,
    CapsConfig,
    ModelBudgetConfig,
    RunWindow,
    SnoozeHireConfig,
)
from snoozehire.contracts.connectors import Notification, NotificationKind, NotifyResult, Priority
from snoozehire.contracts.driver import Usage
from snoozehire.contracts.errors import (
    AutonomyDisabled,
    BudgetExceeded,
    IdempotencyConflict,
    KillSwitchEngaged,
    ModulePaused,
    NotFound,
    PolicyRefused,
)
from snoozehire.contracts.policy import (
    AuditSink,
    AutonomyAction,
    BudgetCharge,
    BudgetKind,
    IdempotencyKey,
    KillSwitch,
    ModuleName,
    PauseReason,
    PolicyRefusal,
    PolicyService,
    SideEffectKind,
    SideEffectOutcome,
    SideEffectRequest,
)
from snoozehire.policy import LinkedInBudget, SqlPolicyService, limit_for
from snoozehire.store.audit import SqlAuditSink
from snoozehire.store.db import Database
from snoozehire.store.models import ContactRow, IdempotencyKeyRow, SuppressionRow
from tests.core.conftest import MutableClock

ASHA = "asha"
M = ModuleName


class RecordingNotifier:
    """A Notifier that keeps what it was asked to send."""

    name = "recording"

    def __init__(self) -> None:
        self.sent: list[Notification] = []

    async def notify(self, notification: Notification) -> NotifyResult:
        self.sent.append(notification)
        return NotifyResult(channel=self.name, delivered=True)


def _config(**update: Any) -> SnoozeHireConfig:
    base: dict[str, Any] = {"member_id": ASHA, "timezone": "Asia/Kolkata"}
    base.update(update)
    return SnoozeHireConfig.model_validate(base)


@pytest.fixture
def configs() -> StaticConfigProvider:
    return StaticConfigProvider(
        [
            _config(caps=CapsConfig(applications_per_day=3, linkedin_actions_per_day=5)),
            SnoozeHireConfig(member_id="bob", timezone="UTC"),
        ]
    )


@pytest.fixture
def notifier() -> RecordingNotifier:
    return RecordingNotifier()


@pytest.fixture
def policy(
    db: Database, configs: StaticConfigProvider, clock: MutableClock, notifier: RecordingNotifier
) -> SqlPolicyService:
    return SqlPolicyService(db, configs, clock=clock, notifier=notifier)


def submit(opp: str, member: str = ASHA, **extra: Any) -> SideEffectRequest:
    return SideEffectRequest(
        kind=SideEffectKind.SUBMIT_APPLICATION,
        member_id=member,
        module=M.APPLY,
        opportunity_id=opp,
        idempotency_key=IdempotencyKey.for_submit(member, opp),
        reason="eligible and tailored",
        **extra,
    )


def email(contact: str, member: str = ASHA) -> SideEffectRequest:
    return SideEffectRequest(
        kind=SideEffectKind.SEND_EMAIL,
        member_id=member,
        module=M.OUTREACH,
        idempotency_key=IdempotencyKey.for_email(member, contact, "default"),
    )


def linkedin_action(module: ModuleName = M.INBOX) -> SideEffectRequest:
    return SideEffectRequest(kind=SideEffectKind.LINKEDIN_ACTION, member_id=ASHA, module=module)


async def _used(policy: SqlPolicyService, kind: BudgetKind, member: str = ASHA) -> float:
    return sum(s.used for s in await policy.budget_status(member) if s.kind is kind)


# --------------------------------------------------------------------------- protocols


def test_implements_the_contracts(policy: SqlPolicyService, db: Database) -> None:
    assert isinstance(policy, PolicyService)
    assert isinstance(policy.kill_switch, KillSwitch)
    assert isinstance(SqlAuditSink(db), AuditSink)


def test_every_budget_kind_has_a_limit() -> None:
    """No budget is silently unlimited; only the optional T4 run budget defaults to off."""
    config = SnoozeHireConfig()
    for kind in BudgetKind:
        limit = limit_for(config, kind)
        if kind is BudgetKind.INPUT_TOKENS_PER_RUN:
            assert limit is None
        else:
            assert limit is not None, kind
    run = SnoozeHireConfig(budgets=ModelBudgetConfig(max_input_tokens_per_run=10))
    assert limit_for(run, BudgetKind.INPUT_TOKENS_PER_RUN) == 10
    assert limit_for(config, BudgetKind.LLM_TURNS_PER_APPLICATION, known_portal=True) == 15
    assert limit_for(config, BudgetKind.LLM_TURNS_PER_APPLICATION, known_portal=False) == 40


# --------------------------------------------------------------------------- exactly once (R1)


async def test_submit_is_exactly_once(policy: SqlPolicyService) -> None:
    auth = await policy.authorize(submit("opp-1"))
    await policy.complete(auth, SideEffectOutcome.DONE)
    with pytest.raises(IdempotencyConflict):
        await policy.authorize(submit("opp-1"))
    decision = await policy.check(submit("opp-1"))
    assert not decision.allowed
    assert decision.refusal is PolicyRefusal.DUPLICATE


async def test_reserved_key_blocks_a_second_run_before_completion(policy: SqlPolicyService) -> None:
    """H3: an overlapping run cannot submit while the first one is still in flight."""
    await policy.authorize(submit("opp-1"))
    with pytest.raises(IdempotencyConflict):
        await policy.authorize(submit("opp-1"))


async def test_not_performed_releases_the_key_and_refunds(policy: SqlPolicyService) -> None:
    auth = await policy.authorize(submit("opp-1"))
    assert await _used(policy, BudgetKind.APPLICATIONS_PER_DAY) == 1
    await policy.complete(auth, SideEffectOutcome.NOT_PERFORMED)
    assert await _used(policy, BudgetKind.APPLICATIONS_PER_DAY) == 0
    await policy.complete(auth, SideEffectOutcome.NOT_PERFORMED)  # idempotent, no double refund
    assert await _used(policy, BudgetKind.APPLICATIONS_PER_DAY) == 0
    retry = await policy.authorize(submit("opp-1"))
    assert retry.id != auth.id


async def test_uncertain_keeps_the_key_until_resolved(policy: SqlPolicyService) -> None:
    """BF2: an unconfirmed submit is never retried blindly."""
    auth = await policy.authorize(submit("opp-1"))
    await policy.complete(auth, SideEffectOutcome.UNCERTAIN)
    with pytest.raises(IdempotencyConflict):
        await policy.authorize(submit("opp-1"))
    await policy.complete(auth, SideEffectOutcome.DONE)  # the re-check found the confirmation
    with pytest.raises(ValueError, match="already ended"):
        await policy.complete(auth, SideEffectOutcome.NOT_PERFORMED)


async def test_forged_authorizations_are_rejected(policy: SqlPolicyService) -> None:
    auth = await policy.authorize(submit("opp-1"))
    with pytest.raises(NotFound):
        await policy.complete(auth.model_copy(update={"id": "auth-forged"}), SideEffectOutcome.DONE)
    other = auth.model_copy(update={"request": submit("opp-2")})
    with pytest.raises(NotFound):
        await policy.complete(other, SideEffectOutcome.NOT_PERFORMED)


async def test_concurrent_submits_of_one_job_from_two_engines(
    db: Database, db2: Database, configs: StaticConfigProvider, clock: MutableClock
) -> None:
    """R1 across overlapping runs and processes: exactly one authorisation wins."""
    a = SqlPolicyService(db, configs, clock=clock)
    b = SqlPolicyService(db2, configs, clock=clock)
    results = await asyncio.gather(
        *((a if i % 2 else b).authorize(submit("opp-1")) for i in range(10)),
        return_exceptions=True,
    )
    assert sum(not isinstance(r, BaseException) for r in results) == 1
    assert all(isinstance(r, IdempotencyConflict) for r in results if isinstance(r, BaseException))
    async with db.session() as session:
        keys = (await session.execute(select(IdempotencyKeyRow))).scalars().all()
    assert len(keys) == 1


async def test_concurrent_submits_never_exceed_the_cap(
    db: Database, db2: Database, configs: StaticConfigProvider, clock: MutableClock
) -> None:
    a = SqlPolicyService(db, configs, clock=clock)
    b = SqlPolicyService(db2, configs, clock=clock)
    results = await asyncio.gather(
        *((a if i % 2 else b).authorize(submit(f"opp-{i}")) for i in range(9)),
        return_exceptions=True,
    )
    assert sum(not isinstance(r, BaseException) for r in results) == 3  # applications_per_day
    assert all(isinstance(r, BudgetExceeded) for r in results if isinstance(r, BaseException))
    assert await _used(a, BudgetKind.APPLICATIONS_PER_DAY) == 3


# --------------------------------------------------------------------------- caps (S1)


async def test_daily_cap_applies_even_without_a_charge_and_resets_next_day(
    policy: SqlPolicyService, clock: MutableClock
) -> None:
    for i in range(3):
        await policy.authorize(submit(f"opp-{i}"))
    with pytest.raises(BudgetExceeded) as exc:
        await policy.authorize(submit("opp-9"))
    assert exc.value.kind is BudgetKind.APPLICATIONS_PER_DAY
    clock.advance(days=1)
    await policy.authorize(submit("opp-9"))  # the refused key was never reserved


async def test_a_caller_subject_cannot_open_a_fresh_daily_counter(
    policy: SqlPolicyService,
) -> None:
    for i in range(3):
        await policy.authorize(submit(f"opp-{i}"))
    sneaky = submit(
        "opp-9",
        charges=[BudgetCharge(kind=BudgetKind.APPLICATIONS_PER_DAY, subject="fresh-counter")],
    )
    with pytest.raises(BudgetExceeded):
        await policy.authorize(sneaky)


async def test_days_follow_the_members_time_zone(
    policy: SqlPolicyService, clock: MutableClock
) -> None:
    """S1: 23:50 and 00:10 in Asia/Kolkata are two days, though both are 18:xx UTC."""
    clock.now = datetime(2026, 11, 30, 18, 20, tzinfo=UTC)  # 23:50 IST
    for i in range(3):
        await policy.authorize(submit(f"opp-{i}"))
    with pytest.raises(BudgetExceeded):
        await policy.authorize(submit("opp-3"))
    clock.advance(minutes=20)  # 00:10 IST on the next day, still 30 Nov in UTC
    await policy.authorize(submit("opp-3"))


async def test_check_reports_without_consuming(policy: SqlPolicyService) -> None:
    decision = await policy.check(submit("opp-1"))
    assert decision.allowed
    assert decision.remaining[BudgetKind.APPLICATIONS_PER_DAY] == 2
    assert await _used(policy, BudgetKind.APPLICATIONS_PER_DAY) == 0
    await policy.authorize(submit("opp-1"))  # the check did not reserve the key


async def test_members_have_separate_budgets(policy: SqlPolicyService) -> None:
    for i in range(3):
        await policy.authorize(submit(f"opp-{i}"))
    await policy.authorize(submit("opp-0", member="bob"))
    assert await _used(policy, BudgetKind.APPLICATIONS_PER_DAY, member="bob") == 1


async def test_company_cap_normalises_names_and_restarts_after_cooldown(
    db: Database, clock: MutableClock
) -> None:
    """A8: per-company cap within the cooldown; 'Acme Pvt. Ltd.' and 'ACME' are one."""
    configs = StaticConfigProvider(
        [_config(caps=CapsConfig(active_applications_per_company=2, reapply_cooldown_days=90))]
    )
    policy = SqlPolicyService(db, configs, clock=clock)

    def with_company(opp: str, company: str) -> SideEffectRequest:
        charge = BudgetCharge(kind=BudgetKind.ACTIVE_APPLICATIONS_PER_COMPANY, subject=company)
        return submit(opp, charges=[charge])

    await policy.authorize(with_company("opp-1", "Acme Pvt. Ltd."))
    await policy.authorize(with_company("opp-2", "ACME"))
    with pytest.raises(BudgetExceeded) as exc:
        await policy.authorize(with_company("opp-3", "acme"))
    assert exc.value.kind is BudgetKind.ACTIVE_APPLICATIONS_PER_COMPANY
    await policy.authorize(with_company("opp-4", "Globex"))
    clock.advance(days=91)
    await policy.authorize(with_company("opp-3", "Acme"))


async def test_company_budget_needs_a_subject(policy: SqlPolicyService) -> None:
    request = submit("opp-1", charges=[BudgetCharge(kind=BudgetKind.CONTACTS_PER_COMPANY)])
    with pytest.raises(ValueError, match="needs a subject"):
        await policy.authorize(request)


async def test_otp_reads_are_capped_per_form(policy: SqlPolicyService) -> None:
    """BF4: the OTP mailbox is read at most twice per form."""
    otp = SideEffectRequest(
        kind=SideEffectKind.FETCH_OTP, member_id=ASHA, module=M.APPLY, opportunity_id="opp-1"
    )
    for _ in range(2):
        await policy.authorize(otp)
    with pytest.raises(BudgetExceeded) as exc:
        await policy.authorize(otp)
    assert exc.value.kind is BudgetKind.OTP_READS_PER_FORM


# --------------------------------------------------------------------------- LinkedIn (S1)


async def test_one_linkedin_budget_shared_by_every_module(policy: SqlPolicyService) -> None:
    discovery = LinkedInBudget(policy, ASHA, M.DISCOVERY)
    inbox = LinkedInBudget(policy, ASHA, M.INBOX)
    assert await discovery.spend(3) == 2
    refused = await inbox.try_spend(3)
    assert not refused.allowed
    assert refused.refusal is PolicyRefusal.CAP_REACHED
    assert await _used(policy, BudgetKind.LINKEDIN_ACTIONS_PER_DAY) == 3  # nothing charged
    assert await inbox.spend(2) == 0
    with pytest.raises(PolicyRefused):
        await discovery.spend()
    with pytest.raises(BudgetExceeded):
        await policy.authorize(linkedin_action())
    with pytest.raises(ValueError, match="actions"):
        await inbox.spend(0)


# --------------------------------------------------------------------------- kill switch (H7)


async def test_kill_switch_stops_everything_across_processes(
    policy: SqlPolicyService, db2: Database, configs: StaticConfigProvider, clock: MutableClock
) -> None:
    other_process = SqlPolicyService(db2, configs, clock=clock)
    await other_process.kill_switch.engage(member_id=None, reason="owner said stop", actor="cli")
    with pytest.raises(KillSwitchEngaged, match="owner said stop"):
        await policy.authorize(submit("opp-1"))
    decision = await policy.check(submit("opp-1"))
    assert decision.refusal is PolicyRefusal.KILL_SWITCH
    charge = await policy.charge(
        ASHA, M.DISCOVERY, [BudgetCharge(kind=BudgetKind.POST_SCANS_PER_DAY)]
    )
    assert charge.refusal is PolicyRefusal.KILL_SWITCH
    assert await policy.kill_switch.is_engaged("bob")
    await policy.kill_switch.release(member_id=None, actor="cli")
    await policy.authorize(submit("opp-1"))


async def test_member_kill_switch_only_stops_that_member(
    policy: SqlPolicyService, notifier: RecordingNotifier
) -> None:
    state = await policy.kill_switch.engage(member_id=ASHA, reason="travel", actor="member:asha")
    assert state.engaged
    with pytest.raises(KillSwitchEngaged):
        await policy.authorize(submit("opp-1"))
    await policy.authorize(submit("opp-1", member="bob"))
    assert (await policy.kill_switch.state(ASHA)).reason == "travel"
    assert not (await policy.kill_switch.state(None)).engaged
    assert [n.kind for n in notifier.sent] == [NotificationKind.KILL_SWITCH]


# --------------------------------------------------------------------------- pauses (H7)


async def test_pauses_per_module_and_for_all(
    policy: SqlPolicyService, notifier: RecordingNotifier
) -> None:
    await policy.pause(ASHA, M.APPLY, PauseReason.MANUAL, "member asked")
    with pytest.raises(ModulePaused):
        await policy.authorize(submit("opp-1"))
    await policy.authorize(email("contact-1"))  # outreach still runs
    assert await policy.paused_reason(ASHA, M.APPLY) is PauseReason.MANUAL
    await policy.pause(ASHA, None, PauseReason.TOKEN_INVALID, "expired")
    assert await policy.paused_reason(ASHA, M.OUTREACH) is PauseReason.TOKEN_INVALID
    assert await policy.paused_reason(ASHA, M.APPLY) is PauseReason.MANUAL  # specific first
    await policy.resume(ASHA, None)
    assert await policy.paused_reason(ASHA, M.OUTREACH) is None
    assert await policy.paused_reason(ASHA, M.APPLY) is PauseReason.MANUAL
    await policy.resume_everything(ASHA)
    assert await policy.pauses(ASHA) == {}
    assert notifier.sent[0].priority is Priority.HIGH
    assert notifier.sent[1].kind is NotificationKind.TOKEN_INVALID


async def test_timed_pause_lifts_itself(policy: SqlPolicyService, clock: MutableClock) -> None:
    until = datetime(2026, 11, 30, 11, 0, tzinfo=UTC)
    await policy.pause(ASHA, M.APPLY, PauseReason.BUDGET_STOP, until=until)
    assert await policy.paused_reason(ASHA, M.APPLY) is PauseReason.BUDGET_STOP
    clock.advance(hours=2)
    assert await policy.paused_reason(ASHA, M.APPLY) is None
    await policy.authorize(submit("opp-1"))


# --------------------------------------------------------------------------- dry run, window, autonomy


async def test_dry_run_requests_are_never_authorised(policy: SqlPolicyService) -> None:
    with pytest.raises(PolicyRefused) as exc:
        await policy.authorize(submit("opp-1", dry_run=True))
    assert exc.value.refusal is PolicyRefusal.DRY_RUN
    await policy.authorize(submit("opp-1"))  # the dry run reserved nothing


async def test_config_dry_run_blocks_submit_and_send_only(
    db: Database, clock: MutableClock
) -> None:
    """H4: everything except submit and send."""
    policy = SqlPolicyService(db, StaticConfigProvider([_config(dry_run=True)]), clock=clock)
    for request in (submit("opp-1"), email("contact-1")):
        with pytest.raises(PolicyRefused, match="dry"):
            await policy.authorize(request)
    await policy.authorize(linkedin_action())


async def test_run_window_holds_apply_but_not_inbox(db: Database, clock: MutableClock) -> None:
    """H10: the overnight window in the member's zone; daytime inbox checks still run."""
    window = RunWindow(start=time(22), end=time(6), timezone="Asia/Kolkata")
    policy = SqlPolicyService(db, StaticConfigProvider([_config(run_window=window)]), clock=clock)
    with pytest.raises(PolicyRefused) as exc:  # 15:30 IST
        await policy.authorize(submit("opp-1"))
    assert exc.value.refusal is PolicyRefusal.OUTSIDE_RUN_WINDOW
    await policy.authorize(linkedin_action(M.INBOX))
    clock.now = datetime(2026, 11, 30, 18, 0, tzinfo=UTC)  # 23:30 IST
    await policy.authorize(submit("opp-1"))


def _create_account(host: str) -> SideEffectRequest:
    return SideEffectRequest(
        kind=SideEffectKind.CREATE_ACCOUNT,
        member_id=ASHA,
        module=M.APPLY,
        idempotency_key=IdempotencyKey.for_account(ASHA, host),
    )


_SIGN_IN = SideEffectRequest(
    kind=SideEffectKind.FILL_CREDENTIAL,
    member_id=ASHA,
    module=M.APPLY,
    autonomy=AutonomyAction.PORTAL_SIGN_IN,
)


async def test_autonomy_switches(db: Database, clock: MutableClock) -> None:
    """H6: every switch defaults to automatic, account creation and portal sign-in
    included (B3, B5, since 30 November 2026); each one can be turned off."""
    policy = SqlPolicyService(
        db, StaticConfigProvider([_config(autonomy=AutonomyConfig(submit=False))]), clock=clock
    )
    with pytest.raises(AutonomyDisabled):
        await policy.authorize(submit("opp-1"))
    await policy.authorize(_create_account("careers.example.com"))
    await policy.authorize(_SIGN_IN)
    await policy.authorize(email("contact-1"))

    off = AutonomyConfig(account_creation=False, portal_sign_in=False)
    policy = SqlPolicyService(db, StaticConfigProvider([_config(autonomy=off)]), clock=clock)
    with pytest.raises(AutonomyDisabled):
        await policy.authorize(_create_account("jobs.example.org"))
    with pytest.raises(AutonomyDisabled):
        await policy.authorize(_SIGN_IN)


# --------------------------------------------------------------------------- recipients (O6)


async def test_suppressed_recipients_are_refused(db: Database, policy: SqlPolicyService) -> None:
    async with db.transaction() as session:
        session.add_all(
            [
                ContactRow(id="c-1", member_id=ASHA, email="hr@optout.example.com"),
                ContactRow(id="c-2", member_id=ASHA, email="jo@blocked.example.org"),
                ContactRow(id="c-3", member_id=ASHA, email="ok@example.net", allowlisted=True),
                SuppressionRow(member_id=ASHA, address="hr@optout.example.com"),
                SuppressionRow(member_id=ASHA, address="blocked.example.org"),
            ]
        )
    for contact in ("c-1", "c-2"):
        with pytest.raises(PolicyRefused) as exc:
            await policy.authorize(email(contact))
        assert exc.value.refusal is PolicyRefusal.SUPPRESSED
    await policy.authorize(email("c-3"))
    await policy.authorize(email("c-unknown"))  # not strict: outreach owns the allowlist


async def test_strict_recipients_need_an_allowlisted_contact(
    db: Database, configs: StaticConfigProvider, clock: MutableClock
) -> None:
    policy = SqlPolicyService(db, configs, clock=clock, strict_recipients=True)
    async with db.transaction() as session:
        session.add_all(
            [
                ContactRow(id="c-1", member_id=ASHA, email="a@example.com"),
                ContactRow(id="c-2", member_id=ASHA, email="b@example.com", allowlisted=True),
            ]
        )
    for contact in ("c-1", "c-unknown"):
        with pytest.raises(PolicyRefused) as exc:
            await policy.authorize(email(contact))
        assert exc.value.refusal is PolicyRefusal.NOT_ALLOWLISTED
    await policy.authorize(email("c-2"))


# --------------------------------------------------------------------------- T7, T4


async def test_t7_turn_budget_known_and_unknown_portals(policy: SqlPolicyService) -> None:
    assert (await policy.record_usage(ASHA, "opp-1", Usage(turns=10), known_portal=True)).allowed
    refused = await policy.record_usage(ASHA, "opp-1", Usage(turns=6), known_portal=True)
    assert refused.refusal is PolicyRefusal.CAP_REACHED
    assert "llm_turns_per_application" in refused.detail
    assert (await policy.record_usage(ASHA, "opp-2", Usage(turns=16), known_portal=False)).allowed
    tokens = Usage(input_tokens=1_000, cache_read_input_tokens=3_000_000)
    assert not (await policy.record_usage(ASHA, "opp-3", tokens, known_portal=True)).allowed
    total = await policy.usage_for(ASHA, "opp-1")
    assert total.turns == 16
    assert (await policy.usage_for(ASHA)).turns == 32


async def test_run_budget_stop_pauses_until_local_midnight(
    db: Database, clock: MutableClock, notifier: RecordingNotifier
) -> None:
    """T4/H7: the per-run token budget stops the run and pauses the module."""
    config = _config(budgets=ModelBudgetConfig(max_input_tokens_per_run=1_000))
    policy = SqlPolicyService(db, StaticConfigProvider([config]), clock=clock, notifier=notifier)

    def run_tokens(amount: float) -> list[BudgetCharge]:
        return [BudgetCharge(kind=BudgetKind.INPUT_TOKENS_PER_RUN, amount=amount, subject="run-1")]

    assert (await policy.charge(ASHA, M.APPLY, run_tokens(800))).allowed
    refused = await policy.charge(ASHA, M.APPLY, run_tokens(300))
    assert refused.refusal is PolicyRefusal.CAP_REACHED
    assert await policy.paused_reason(ASHA, M.APPLY) is PauseReason.BUDGET_STOP
    assert notifier.sent[-1].kind is NotificationKind.PAUSED
    clock.now = datetime(2026, 11, 30, 18, 31, tzinfo=UTC)  # 00:01 IST next day
    assert await policy.paused_reason(ASHA, M.APPLY) is None


# --------------------------------------------------------------------------- audit (PR-6)


async def test_grants_refusals_and_completions_are_audited(
    db: Database, policy: SqlPolicyService
) -> None:
    auth = await policy.authorize(submit("opp-1"))
    await policy.complete(auth, SideEffectOutcome.DONE)
    with pytest.raises(IdempotencyConflict):
        await policy.authorize(submit("opp-1"))
    events = await SqlAuditSink(db).list_for_member(ASHA)
    actions = [(e.action, e.outcome) for e in reversed(events)]
    assert actions == [
        ("policy.authorize", "granted"),
        ("policy.complete", "done"),
        ("policy.refuse", "duplicate"),
    ]
    assert events[-1].reason == "eligible and tailored"
    assert events[0].details["opportunity_id"] == "opp-1"


async def test_a_fresh_budget_starts_a_jobs_t7_counters_again(policy: SqlPolicyService) -> None:
    """The member's "try again with a fresh AI budget": the job's per-application
    counters start from zero; other jobs and the usage history are untouched."""
    await policy.record_usage(ASHA, "opp-1", Usage(turns=16, output_tokens=900), known_portal=True)
    await policy.record_usage(ASHA, "opp-2", Usage(turns=16), known_portal=True)
    assert not (await policy.record_usage(ASHA, "opp-1", Usage(), known_portal=True)).allowed
    await policy.reset_application_budget(ASHA, "opp-1", actor="member:asha")
    fresh = await policy.record_usage(ASHA, "opp-1", Usage(), known_portal=True)
    assert fresh.allowed
    assert fresh.remaining[BudgetKind.LLM_TURNS_PER_APPLICATION] == 15
    assert not (await policy.record_usage(ASHA, "opp-2", Usage(), known_portal=True)).allowed
    assert (await policy.usage_for(ASHA, "opp-1")).turns == 16  # history kept
