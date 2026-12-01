"""Contract additions made at integration (docs/build/BUILD_BRIEF.md section 5):
``record_performed`` (BF2, R1), the zero-usage probe (T7), ``recipient`` (O6),
``KillSwitch.state`` (H7) and the opportunity store's ``record_preparation``,
``record_signal`` and back-dated ``transition`` (C10, E7, ON10)."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest
from sqlalchemy import func, select

from snoozehire.config import StaticConfigProvider
from snoozehire.contracts.config import AutonomyConfig, CapsConfig, SnoozeHireConfig
from snoozehire.contracts.driver import Usage
from snoozehire.contracts.errors import IdempotencyConflict, PolicyRefused
from snoozehire.contracts.jobs import (
    ApplyRoute,
    ApplyRouteKind,
    JobPosting,
    LifecycleState,
    PortalKind,
    ScreeningDecision,
    SourceKind,
    SourceRef,
)
from snoozehire.contracts.policy import (
    BudgetKind,
    IdempotencyKey,
    ModuleName,
    PauseReason,
    PolicyRefusal,
    SideEffectKind,
    SideEffectRequest,
)
from snoozehire.policy import SqlPolicyService
from snoozehire.store.db import Database
from snoozehire.store.models import ContactRow, SuppressionRow, UsageRecordRow
from snoozehire.store.opportunities import SqlOpportunityStore
from tests.contracts.fakes import InMemoryOpportunityStore, InMemoryPolicy
from tests.core.conftest import MutableClock

ASHA = "asha"


def _config(**update: Any) -> SnoozeHireConfig:
    base: dict[str, Any] = {"member_id": ASHA, "timezone": "Asia/Kolkata"}
    base.update(update)
    return SnoozeHireConfig.model_validate(base)


def _submit(opp: str = "opp-1") -> SideEffectRequest:
    return SideEffectRequest(
        kind=SideEffectKind.SUBMIT_APPLICATION,
        member_id=ASHA,
        module=ModuleName.APPLY,
        opportunity_id=opp,
        idempotency_key=IdempotencyKey.for_submit(ASHA, opp),
        reason="BF2 backstop: unplanned submit",
    )


def _email(recipient: str, contact: str = "c-x") -> SideEffectRequest:
    return SideEffectRequest(
        kind=SideEffectKind.SEND_EMAIL,
        member_id=ASHA,
        module=ModuleName.OUTREACH,
        idempotency_key=IdempotencyKey.for_email(ASHA, contact, "default"),
        recipient=recipient,
    )


def _posting() -> JobPosting:
    return JobPosting(
        title="Backend Engineer",
        company="Acme Careers Testbed",
        apply_route=ApplyRoute(
            kind=ApplyRouteKind.EXTERNAL_PORTAL,
            url="http://acme-careers.localhost/jobs/backend-1/apply",
            portal=PortalKind.TESTBED,
        ),
        source_refs=[SourceRef(source=SourceKind.TESTBED, source_job_id="backend-1")],
    )


# --------------------------------------------------------------------------- record_performed


async def test_record_performed_ignores_every_guard_and_consumes_the_key(
    db: Database, clock: MutableClock
) -> None:
    """An unplanned submit already happened: the key is used even with the kill switch
    on, the module paused, submit autonomy off and the daily cap at zero (R1, BF2)."""
    configs = StaticConfigProvider(
        [
            _config(
                autonomy=AutonomyConfig(submit=False),
                caps=CapsConfig(applications_per_day=0),
                dry_run=True,
            )
        ]
    )
    policy = SqlPolicyService(db, configs, clock=clock)
    await policy.kill_switch.engage(member_id=ASHA, reason="test", actor="member:asha")
    await policy.pause(ASHA, ModuleName.APPLY, PauseReason.MANUAL, "test")

    assert await policy.record_performed(_submit()) is True
    assert await policy.key_status(ASHA, IdempotencyKey.for_submit(ASHA, "opp-1")) == "done"
    assert await policy.record_performed(_submit()) is False  # used: never twice

    await policy.kill_switch.release(member_id=ASHA, actor="member:asha")
    await policy.resume(ASHA, ModuleName.APPLY)
    # With every guard open (another engine on the same database), the key still holds.
    open_config = _config(autonomy=AutonomyConfig(submit=True))
    permissive = SqlPolicyService(db, StaticConfigProvider([open_config]), clock=clock)
    with pytest.raises(IdempotencyConflict):
        await permissive.authorize(_submit().model_copy(update={"reason": "retry"}))
    used = {s.kind: s.used for s in await policy.budget_status(ASHA)}
    assert used[BudgetKind.APPLICATIONS_PER_DAY] == 1.0  # counted even over the cap


async def test_record_performed_in_the_fake_matches() -> None:
    policy = InMemoryPolicy()
    assert await policy.record_performed(_submit()) is True
    assert await policy.record_performed(_submit()) is False
    with pytest.raises(IdempotencyConflict):
        await policy.authorize(_submit())


# --------------------------------------------------------------------------- usage probe (T7)


async def test_zero_usage_is_a_read_only_probe(db: Database, clock: MutableClock) -> None:
    policy = SqlPolicyService(db, StaticConfigProvider([_config()]), clock=clock)
    decision = await policy.record_usage(ASHA, "opp-1", Usage(), known_portal=True)
    assert decision.allowed
    async with db.session() as session:
        rows = (await session.execute(select(func.count()).select_from(UsageRecordRow))).scalar()
    assert rows == 0
    await policy.record_usage(ASHA, "opp-1", Usage(turns=2, input_tokens=10), known_portal=True)
    async with db.session() as session:
        rows = (await session.execute(select(func.count()).select_from(UsageRecordRow))).scalar()
    assert rows == 1


# --------------------------------------------------------------------------- recipient (O6)


async def test_recipient_field_drives_suppression_and_allowlist(
    db: Database, clock: MutableClock
) -> None:
    async with db.transaction() as session:
        session.add_all(
            [
                ContactRow(id="c-ok", member_id=ASHA, email="ok@example.net", allowlisted=True),
                ContactRow(id="c-new", member_id=ASHA, email="new@example.net"),
                SuppressionRow(member_id=ASHA, address="@blocked.example.org"),
                SuppressionRow(member_id=ASHA, address="gone@example.com"),
            ]
        )
    lenient = SqlPolicyService(db, StaticConfigProvider([_config()]), clock=clock)
    for address in ("Gone@Example.com", "hr@blocked.example.org"):
        with pytest.raises(PolicyRefused) as exc:
            await lenient.authorize(_email(address))
        assert exc.value.refusal is PolicyRefusal.SUPPRESSED
    await lenient.authorize(_email("someone@else.example", contact="c-y"))

    strict = SqlPolicyService(
        db, StaticConfigProvider([_config()]), clock=clock, strict_recipients=True
    )
    for address in ("new@example.net", "stranger@example.net"):
        with pytest.raises(PolicyRefused) as exc:
            await strict.authorize(_email(address, contact=f"c-{address[:3]}"))
        assert exc.value.refusal is PolicyRefusal.NOT_ALLOWLISTED
    await strict.authorize(_email("OK@example.net", contact="c-ok"))


# --------------------------------------------------------------------------- kill switch (H7)


async def test_kill_switch_state_reads_one_scope(db: Database, clock: MutableClock) -> None:
    policy = SqlPolicyService(db, StaticConfigProvider([_config()]), clock=clock)
    await policy.kill_switch.engage(member_id=ASHA, reason="mine", actor="member:asha")
    assert (await policy.kill_switch.state(ASHA)).engaged
    assert not (await policy.kill_switch.state(None)).engaged
    await policy.kill_switch.engage(member_id=None, reason="all", actor="admin:root")
    assert (await policy.kill_switch.state(None)).engaged


# --------------------------------------------------------------------------- store (C10, E7, ON10)


@pytest.mark.parametrize("backend", ["sql", "memory"])
async def test_preparation_signal_and_backdated_transition(db: Database, backend: str) -> None:
    store = SqlOpportunityStore(db) if backend == "sql" else InMemoryOpportunityStore()
    opp = (await store.upsert_posting(ASHA, _posting())).opportunity
    decision = ScreeningDecision(eligible=True, outcome=LifecycleState.SCREENED_ELIGIBLE)
    await store.record_screening(ASHA, opp.id, decision)
    prepared = await store.record_preparation(
        ASHA, opp.id, ats_score=91.5, resume_sha256="a" * 64, fact_bank_version=3
    )
    assert (prepared.ats_score, prepared.resume_sha256) == (91.5, "a" * 64)
    assert prepared.fact_bank_version == 3

    at = datetime(2026, 11, 1, 9, 30, tzinfo=UTC)
    signal = await store.record_signal(ASHA, opp.id, at=at, next_action="reply to the recruiter")
    assert signal.last_signal_at == at
    assert signal.next_action == "reply to the recruiter"
    assert signal.state is LifecycleState.SCREENED_ELIGIBLE

    applied = datetime(2026, 10, 2, tzinfo=UTC)
    await store.transition(ASHA, opp.id, LifecycleState.PREPARED, reason="t", actor="engine")
    event = await store.transition(
        ASHA, opp.id, LifecycleState.SUBMITTED, reason="ON10", actor="member:asha", at=applied
    )
    assert event.at == applied
    stored = await store.get(ASHA, opp.id)
    assert stored is not None
    assert stored.applied_at == applied


@pytest.mark.parametrize("backend", ["sql", "memory"])
async def test_a_moved_apply_route_is_stored(db: Database, backend: str) -> None:
    """B1: a LinkedIn job that applies on the company's site keeps that route."""
    store = SqlOpportunityStore(db) if backend == "sql" else InMemoryOpportunityStore()
    opp = (await store.upsert_posting(ASHA, _posting())).opportunity
    route = ApplyRoute(
        kind=ApplyRouteKind.EXTERNAL_PORTAL,
        url="https://careers.initech.example/jobview/7",
        portal=PortalKind.UNKNOWN,
    )
    moved = await store.set_apply_route(ASHA, opp.id, route)
    assert moved.posting.apply_route == route
    stored = await store.get(ASHA, opp.id)
    assert stored is not None
    assert stored.posting.apply_route == route
    assert stored.posting.title == opp.posting.title
