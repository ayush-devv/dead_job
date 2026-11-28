"""The in-memory fakes satisfy the protocols and behave like the contracts say (R1, H7, X8)."""

from __future__ import annotations

import pytest

from snoozehire.contracts.config import AutonomyConfig
from snoozehire.contracts.driver import Usage
from snoozehire.contracts.errors import (
    AutonomyDisabled,
    BudgetExceeded,
    IdempotencyConflict,
    InvalidTransition,
    KillSwitchEngaged,
    ModulePaused,
    NotFound,
    PolicyRefused,
)
from snoozehire.contracts.jobs import (
    JobPosting,
    LifecycleState,
    OpportunityStore,
    ParkInfo,
    ParkReason,
    ScreeningDecision,
    SourceKind,
    SourceRef,
)
from snoozehire.contracts.policy import (
    AuditEvent,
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
from snoozehire.contracts.resume import AnswerProvider, ScreeningQuestion
from tests.contracts.fakes import (
    InMemoryAuditSink,
    InMemoryKillSwitch,
    InMemoryOpportunityStore,
    InMemoryPolicy,
    StaticAnswerProvider,
)

S = LifecycleState


def test_fakes_satisfy_protocols() -> None:
    store: OpportunityStore = InMemoryOpportunityStore()
    policy: PolicyService = InMemoryPolicy()
    kill: KillSwitch = InMemoryKillSwitch()
    answers: AnswerProvider = StaticAnswerProvider({})
    audit: AuditSink = InMemoryAuditSink()
    for obj, proto in (
        (store, OpportunityStore),
        (policy, PolicyService),
        (kill, KillSwitch),
        (answers, AnswerProvider),
        (audit, AuditSink),
    ):
        assert isinstance(obj, proto)


def _submit(member: str = "asha", opp: str = "opp-1", **extra: object) -> SideEffectRequest:
    data: dict[str, object] = {
        "kind": SideEffectKind.SUBMIT_APPLICATION,
        "member_id": member,
        "module": ModuleName.APPLY,
        "opportunity_id": opp,
        "idempotency_key": IdempotencyKey.for_submit(member, opp),
        "charges": [BudgetCharge(kind=BudgetKind.APPLICATIONS_PER_DAY)],
        "autonomy": AutonomyAction.SUBMIT,
    }
    data.update(extra)
    return SideEffectRequest.model_validate(data)


class TestStore:
    async def test_dedup_merges_sources(self, sample_posting: JobPosting) -> None:
        store = InMemoryOpportunityStore()
        first = await store.upsert_posting("asha", sample_posting)
        again = await store.upsert_posting("asha", sample_posting)
        other_source = sample_posting.model_copy(
            update={"source_refs": [SourceRef(source=SourceKind.JOBSPY, source_job_id="jb-1")]}
        )
        merged = await store.upsert_posting("asha", other_source)
        assert first.created
        assert not again.created
        assert not again.merged_sources
        assert merged.merged_sources
        assert merged.opportunity.id == first.opportunity.id
        assert len(merged.opportunity.posting.source_refs) == 2

    async def test_members_are_isolated(self, sample_posting: JobPosting) -> None:
        store = InMemoryOpportunityStore()
        created = await store.upsert_posting("asha", sample_posting)
        assert await store.get("bina", created.opportunity.id) is None
        assert await store.list_for_member("bina") == []
        with pytest.raises(NotFound):
            await store.transition(
                "bina", created.opportunity.id, S.SCREENED_ELIGIBLE, reason="x", actor="engine"
            )

    async def test_transitions_are_validated_and_recorded(self, sample_posting: JobPosting) -> None:
        store = InMemoryOpportunityStore()
        opp = (await store.upsert_posting("asha", sample_posting)).opportunity
        with pytest.raises(InvalidTransition):
            await store.transition("asha", opp.id, S.SUBMITTED, reason="skip ahead", actor="engine")
        await store.record_screening(
            "asha", opp.id, ScreeningDecision(eligible=True, outcome=S.SCREENED_ELIGIBLE)
        )
        await store.transition("asha", opp.id, S.PREPARED, reason="tailored", actor="engine")
        await store.transition("asha", opp.id, S.SUBMITTED, reason="confirmed", actor="browser")
        current = await store.get("asha", opp.id)
        assert current is not None
        assert current.state is S.SUBMITTED
        assert current.applied_at is not None
        history = await store.history("asha", opp.id)
        assert [e.to_state for e in history] == [S.SCREENED_ELIGIBLE, S.PREPARED, S.SUBMITTED]

    async def test_park_and_unpark(self, sample_posting: JobPosting) -> None:
        store = InMemoryOpportunityStore()
        opp = (await store.upsert_posting("asha", sample_posting)).opportunity
        parked = await store.park("asha", opp.id, ParkInfo(reason=ParkReason.CAPTCHA))
        assert parked.is_parked
        assert [o.id for o in await store.list_for_member("asha", parked=True)] == [opp.id]
        resumed = await store.unpark("asha", opp.id, resolution="solved by member")
        assert not resumed.is_parked


class TestPolicy:
    async def test_second_submit_is_refused(self) -> None:
        policy = InMemoryPolicy()
        auth = await policy.authorize(_submit())
        await policy.complete(auth, SideEffectOutcome.DONE)
        with pytest.raises(IdempotencyConflict):
            await policy.authorize(_submit())
        decision = await policy.check(_submit())
        assert decision.refusal is PolicyRefusal.DUPLICATE

    async def test_uncertain_keeps_key_not_performed_releases_it(self) -> None:
        policy = InMemoryPolicy(limits={BudgetKind.APPLICATIONS_PER_DAY: 5})
        auth = await policy.authorize(_submit(opp="opp-u"))
        await policy.complete(auth, SideEffectOutcome.UNCERTAIN)
        with pytest.raises(IdempotencyConflict):
            await policy.authorize(_submit(opp="opp-u"))
        auth = await policy.authorize(_submit(opp="opp-n"))
        await policy.complete(auth, SideEffectOutcome.NOT_PERFORMED)
        retry = await policy.authorize(_submit(opp="opp-n"))
        assert retry.request.opportunity_id == "opp-n"
        assert policy.used[("asha", BudgetKind.APPLICATIONS_PER_DAY, None)] == 2

    async def test_caps(self) -> None:
        policy = InMemoryPolicy(limits={BudgetKind.APPLICATIONS_PER_DAY: 1})
        await policy.authorize(_submit(opp="opp-1"))
        with pytest.raises(BudgetExceeded):
            await policy.authorize(_submit(opp="opp-2"))

    async def test_kill_switch_pause_dry_run_and_autonomy(self) -> None:
        policy = InMemoryPolicy(autonomy=AutonomyConfig(submit=False))
        with pytest.raises(AutonomyDisabled):
            await policy.authorize(_submit())
        with pytest.raises(PolicyRefused):
            await policy.authorize(_submit(dry_run=True))
        await policy.pause("asha", ModuleName.APPLY, PauseReason.LINKEDIN_WARNING)
        with pytest.raises(ModulePaused):
            await policy.authorize(_submit())
        await policy.resume("asha", ModuleName.APPLY)
        await policy.kill_switch.engage(member_id=None, reason="stop", actor="member:asha")
        with pytest.raises(KillSwitchEngaged):
            await policy.authorize(_submit())
        assert (await policy.check(_submit())).refusal is PolicyRefusal.KILL_SWITCH

    async def test_linkedin_action_budget(self) -> None:
        policy = InMemoryPolicy(limits={BudgetKind.LINKEDIN_ACTIONS_PER_DAY: 2})
        charge = [BudgetCharge(kind=BudgetKind.LINKEDIN_ACTIONS_PER_DAY)]
        assert (await policy.charge("asha", ModuleName.DISCOVERY, charge)).allowed
        assert (await policy.charge("asha", ModuleName.COLLECTOR, charge)).allowed
        refused = await policy.charge("asha", ModuleName.INBOX, charge)
        assert refused.refusal is PolicyRefusal.CAP_REACHED

    async def test_t7_turn_budget(self) -> None:
        policy = InMemoryPolicy()
        assert (await policy.record_usage("asha", "o", Usage(turns=15), known_portal=True)).allowed
        over = await policy.record_usage("asha", "o", Usage(turns=1), known_portal=True)
        assert not over.allowed
        unknown = await policy.record_usage("asha", "u", Usage(turns=40), known_portal=False)
        assert unknown.allowed


async def test_static_answers_and_audit() -> None:
    answers = StaticAnswerProvider({"notice period": "30 days"})
    found = await answers.answer(ScreeningQuestion(text="Notice period"))
    missing = await answers.answer(ScreeningQuestion(text="Favourite colour"))
    assert found is not None
    assert found.value == "30 days"
    assert missing is None
    sink = InMemoryAuditSink()
    await sink.record(AuditEvent(member_id="asha", actor="engine", action="submit"))
    assert sink.events[0].action == "submit"
