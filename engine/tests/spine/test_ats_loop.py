"""The ATS loop: max 3 rounds, target 90, early stop on genuine gaps, best version,
provenance (C3-C8, C10, BF18, T7). No real model: a :class:`FakeDriver` scripts the
tailor and evaluator steps."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

import pytest

from snoozehire.contracts.config import AtsLoopConfig, ModelBudgetConfig
from snoozehire.contracts.driver import BrainDriver, FakeDriver, StepKind, StepResult, StepStatus
from snoozehire.contracts.errors import KillSwitchEngaged, Parked
from snoozehire.contracts.jobs import ParkReason
from snoozehire.contracts.policy import BudgetKind
from snoozehire.contracts.resume import (
    ContactInfo,
    EvaluationReport,
    FactBank,
    JdExtraction,
    LoopStopReason,
    ScoreReport,
    TailoredResume,
)
from snoozehire.driver import TOKEN_INVALID, MeteredDriver
from snoozehire.spine.ats_loop import (
    AtsLoop,
    AtsLoopFailed,
    AtsLoopInput,
    AtsLoopParts,
    combined_score,
    jd_sha256,
)
from snoozehire.spine.steps import JsonDict, MemoryStepRunner, RetryLater
from tests.contracts.fakes import InMemoryPolicy
from tests.spine.resume_fakes import (
    INVENTED,
    DriverTailorer,
    FileRenderer,
    LineChecker,
    ScriptedEvaluator,
    ScriptedScorer,
    StubParseChecker,
    evaluation_result,
    resume_result,
)

JD_TEXT = "We need Python, FastAPI and PostgreSQL. 2+ years."
report = ScriptedScorer.report


@dataclass
class Rig:
    loop: AtsLoop
    fake: FakeDriver
    metered: MeteredDriver
    policy: InMemoryPolicy
    tailorer: DriverTailorer
    evaluator: ScriptedEvaluator
    scorer: ScriptedScorer
    renderer: FileRenderer
    request: AtsLoopInput


def _rig(
    tmp_path: Path,
    fact_bank: FactBank,
    contact: ContactInfo,
    scores: list[ScoreReport],
    *,
    config: AtsLoopConfig | None = None,
    policy: InMemoryPolicy | None = None,
    evaluator: bool = True,
    parse_ok: bool = True,
) -> Rig:
    fake = FakeDriver()
    policy = policy or InMemoryPolicy()
    metered = MeteredDriver(
        fake,
        policy,
        member_id="asha",
        opportunity_id="opp-1",
        budgets=ModelBudgetConfig(),
        known_portal=True,
    )
    tailorer, grader, scorer, renderer = (
        DriverTailorer(),
        ScriptedEvaluator(),
        ScriptedScorer(scores),
        FileRenderer(),
    )
    parts = AtsLoopParts(
        tailorer=tailorer,
        checker=LineChecker(),
        scorer=scorer,
        renderer=renderer,
        evaluator=grader if evaluator else None,
        parse_checker=StubParseChecker(passed=parse_ok),
    )
    request = AtsLoopInput(
        member_id="asha",
        opportunity_id="opp-1",
        fact_bank=fact_bank,
        jd=JdExtraction(
            title="Backend Engineer II",
            company="Acme Careers Testbed",
            required_skills=["Python", "FastAPI", "Kubernetes"],
            keywords=["Python", "FastAPI", "PostgreSQL"],
        ),
        jd_text=JD_TEXT,
        contact=contact,
        out_dir=tmp_path / "out",
    )
    loop = AtsLoop(parts, config or AtsLoopConfig())
    return Rig(loop, fake, metered, policy, tailorer, grader, scorer, renderer, request)


def _queue_round(fake: FakeDriver, *lines: str, evaluation: float | None = 90.0) -> None:
    fake.queue(resume_result(*lines), kind=StepKind.TAILOR)
    if evaluation is not None:
        fake.queue(evaluation_result(evaluation), kind=StepKind.EVALUATE)


def _is_file(path: str) -> bool:
    return Path(path).is_file()


def test_combined_score_formula() -> None:
    evaluation = EvaluationReport(score=100.0)
    assert combined_score(80.0, evaluation, 0.3) == pytest.approx(86.0)
    assert combined_score(80.0, None, 0.3) == pytest.approx(80.0)
    assert combined_score(80.0, evaluation, 0.0) == pytest.approx(80.0)


async def test_target_reached_in_round_one(
    tmp_path: Path, asha_fact_bank: FactBank, asha_contact: ContactInfo
) -> None:
    rig = _rig(tmp_path, asha_fact_bank, asha_contact, [report(92.0)])
    _queue_round(rig.fake, evaluation=95.0)

    result = await rig.loop.run(rig.request, rig.metered)

    prov = result.provenance
    assert prov.stop_reason is LoopStopReason.TARGET_REACHED
    assert prov.chosen_iteration == 1
    assert len(prov.iterations) == 1
    assert prov.jd_sha256 == jd_sha256(JD_TEXT)
    assert prov.fact_bank_version == asha_fact_bank.version
    assert prov.opportunity_id == "opp-1"
    assert "Kubernetes" in prov.keywords
    assert _is_file(prov.artifact.path)
    assert result.chosen.artifact == prov.artifact
    assert prov.artifact.parse_check is not None
    assert prov.artifact.parse_check.passed
    rig.fake.assert_exhausted()


async def test_three_rounds_then_best_version_whatever_its_score(
    tmp_path: Path, asha_fact_bank: FactBank, asha_contact: ContactInfo
) -> None:
    # Round 2 is best; round 3 regresses. No floor: 74 is still submitted (C6).
    scores = [
        report(60.0, missing_in_master=["PostgreSQL"]),
        report(70.0, missing_in_master=["SQL"]),
        report(65.0, missing_in_master=["SQL"]),
    ]
    rig = _rig(tmp_path, asha_fact_bank, asha_contact, scores)
    for evaluation in (60.0, 84.0, 70.0):
        _queue_round(rig.fake, evaluation=evaluation)

    result = await rig.loop.run(rig.request, rig.metered)

    prov = result.provenance
    assert prov.stop_reason is LoopStopReason.MAX_ITERATIONS
    assert [it.iteration for it in prov.iterations] == [1, 2, 3]
    assert [it.combined_score for it in prov.iterations] == pytest.approx([60.0, 74.2, 66.5])
    assert prov.chosen_iteration == 2
    assert [r.iteration for r in rig.renderer.rendered] == [2]  # only the chosen one
    assert rig.scorer.calls == 3
    # The retry targets only keywords the fact bank already has (BF18).
    assert rig.tailorer.requests[1].target_keywords == ["PostgreSQL"]
    assert rig.tailorer.requests[2].target_keywords == ["SQL"]
    assert "Evaluator: solid" in rig.tailorer.requests[1].feedback
    # Every round logs its own usage (C5).
    assert all(it.usage.turns == 2 for it in prov.iterations)


async def test_max_iterations_comes_from_config(
    tmp_path: Path, asha_fact_bank: FactBank, asha_contact: ContactInfo
) -> None:
    config = AtsLoopConfig(max_iterations=1)
    rig = _rig(tmp_path, asha_fact_bank, asha_contact, [report(50.0)], config=config)
    _queue_round(rig.fake, evaluation=50.0)
    result = await rig.loop.run(rig.request, rig.metered)
    assert result.provenance.stop_reason is LoopStopReason.MAX_ITERATIONS
    assert len(result.provenance.iterations) == 1


async def test_genuine_gaps_stop_early(
    tmp_path: Path, asha_fact_bank: FactBank, asha_contact: ContactInfo
) -> None:
    rig = _rig(tmp_path, asha_fact_bank, asha_contact, [report(71.0, gaps=["Kubernetes"])])
    _queue_round(rig.fake, evaluation=80.0)

    result = await rig.loop.run(rig.request, rig.metered)

    assert result.provenance.stop_reason is LoopStopReason.GENUINE_GAPS_ONLY
    assert len(result.provenance.iterations) == 1
    assert result.provenance.chosen_iteration == 1
    rig.fake.assert_exhausted()


async def test_genuine_gaps_with_truthful_targets_keeps_going(
    tmp_path: Path, asha_fact_bank: FactBank, asha_contact: ContactInfo
) -> None:
    scores = [
        report(71.0, missing_in_master=["PostgreSQL"], gaps=["Kubernetes"]),
        report(91.0),
    ]
    rig = _rig(tmp_path, asha_fact_bank, asha_contact, scores)
    _queue_round(rig.fake, evaluation=80.0)
    _queue_round(rig.fake, evaluation=95.0)
    result = await rig.loop.run(rig.request, rig.metered)
    assert result.provenance.stop_reason is LoopStopReason.TARGET_REACHED
    assert result.provenance.chosen_iteration == 2


async def test_early_stop_can_be_disabled(
    tmp_path: Path, asha_fact_bank: FactBank, asha_contact: ContactInfo
) -> None:
    config = AtsLoopConfig(early_stop_on_genuine_gaps=False, max_iterations=2)
    scores = [report(71.0, gaps=["Kubernetes"]), report(72.0, gaps=["Kubernetes"])]
    rig = _rig(tmp_path, asha_fact_bank, asha_contact, scores, config=config)
    _queue_round(rig.fake, evaluation=80.0)
    _queue_round(rig.fake, evaluation=80.0)
    result = await rig.loop.run(rig.request, rig.metered)
    assert result.provenance.stop_reason is LoopStopReason.MAX_ITERATIONS
    assert len(result.provenance.iterations) == 2


async def test_fabricated_round_is_never_chosen_and_not_graded(
    tmp_path: Path, asha_fact_bank: FactBank, asha_contact: ContactInfo
) -> None:
    scores = [report(99.0), report(80.0), report(85.0)]
    rig = _rig(tmp_path, asha_fact_bank, asha_contact, scores)
    _queue_round(rig.fake, f"Led a {INVENTED} Kubernetes migration", evaluation=None)
    _queue_round(rig.fake, evaluation=80.0)
    _queue_round(rig.fake, evaluation=85.0)

    result = await rig.loop.run(rig.request, rig.metered)

    prov = result.provenance
    first = prov.iterations[0]
    assert not first.fabrication.passed
    assert first.evaluation is None  # no evaluator run for a round that cannot be sent
    assert prov.chosen_iteration == 3
    assert len(rig.evaluator.graded) == 2
    assert "Fabrication (new_skill)" in rig.tailorer.requests[1].feedback


async def test_no_truthful_round_parks(
    tmp_path: Path, asha_fact_bank: FactBank, asha_contact: ContactInfo
) -> None:
    rig = _rig(tmp_path, asha_fact_bank, asha_contact, [report(95.0)] * 3)
    for _ in range(3):
        _queue_round(rig.fake, f"{INVENTED} skill", evaluation=None)

    with pytest.raises(AtsLoopFailed) as info:
        await rig.loop.run(rig.request, rig.metered)

    assert info.value.stop_reason is LoopStopReason.FABRICATION_FAILED
    assert len(info.value.iterations) == 3
    assert rig.renderer.rendered == []
    assert info.value.info.step == "prepare"


async def test_evaluator_is_a_separate_run(
    tmp_path: Path, asha_fact_bank: FactBank, asha_contact: ContactInfo
) -> None:
    rig = _rig(tmp_path, asha_fact_bank, asha_contact, [report(95.0)])
    _queue_round(rig.fake, evaluation=95.0)
    await rig.loop.run(rig.request, rig.metered)
    kinds = [spec.kind for spec in rig.fake.calls]
    assert kinds == [StepKind.TAILOR, StepKind.EVALUATE]
    assert rig.fake.calls[0].name != rig.fake.calls[1].name


async def test_without_evaluator_ats_alone_decides(
    tmp_path: Path, asha_fact_bank: FactBank, asha_contact: ContactInfo
) -> None:
    rig = _rig(tmp_path, asha_fact_bank, asha_contact, [report(90.0)], evaluator=False)
    _queue_round(rig.fake, evaluation=None)
    result = await rig.loop.run(rig.request, rig.metered)
    assert result.provenance.stop_reason is LoopStopReason.TARGET_REACHED
    assert result.chosen.evaluation is None


async def test_evaluator_failure_is_not_fit_zero(
    tmp_path: Path, asha_fact_bank: FactBank, asha_contact: ContactInfo
) -> None:
    config = AtsLoopConfig(max_iterations=1)
    rig = _rig(tmp_path, asha_fact_bank, asha_contact, [report(75.0)], config=config)
    rig.fake.queue(resume_result(), kind=StepKind.TAILOR)
    rig.fake.queue(StepResult.failed(StepStatus.ERROR, "grader crashed"), kind=StepKind.EVALUATE)
    result = await rig.loop.run(rig.request, rig.metered)
    assert result.chosen.evaluation is None
    assert result.chosen.combined_score == pytest.approx(75.0)


async def test_budget_exhausted_keeps_best_so_far(
    tmp_path: Path, asha_fact_bank: FactBank, asha_contact: ContactInfo
) -> None:
    # Round 1 (tailor 500 + evaluator 200 output tokens) crosses a 600-token budget.
    policy = InMemoryPolicy(limits={BudgetKind.OUTPUT_TOKENS_PER_APPLICATION: 600})
    scores = [report(70.0, missing_in_master=["SQL"])]
    rig = _rig(tmp_path, asha_fact_bank, asha_contact, scores, policy=policy)
    _queue_round(rig.fake, evaluation=70.0)

    result = await rig.loop.run(rig.request, rig.metered)

    assert result.provenance.stop_reason is LoopStopReason.BUDGET_EXCEEDED
    assert result.provenance.chosen_iteration == 1
    assert len(rig.fake.calls) == 2  # no second tailor step reached the model


async def test_budget_exhausted_before_any_truthful_round_parks(
    tmp_path: Path, asha_fact_bank: FactBank, asha_contact: ContactInfo
) -> None:
    policy = InMemoryPolicy(limits={BudgetKind.OUTPUT_TOKENS_PER_APPLICATION: 100})
    rig = _rig(tmp_path, asha_fact_bank, asha_contact, [report(95.0)], policy=policy)
    _queue_round(rig.fake, f"{INVENTED} skill", evaluation=None)

    with pytest.raises(AtsLoopFailed) as info:
        await rig.loop.run(rig.request, rig.metered)

    assert info.value.stop_reason is LoopStopReason.BUDGET_EXCEEDED
    assert info.value.reason is ParkReason.BUDGET_EXCEEDED


async def test_tailor_failure_after_a_good_round(
    tmp_path: Path, asha_fact_bank: FactBank, asha_contact: ContactInfo
) -> None:
    rig = _rig(tmp_path, asha_fact_bank, asha_contact, [report(70.0, missing_in_master=["SQL"])])
    _queue_round(rig.fake, evaluation=70.0)
    rig.fake.queue(StepResult.failed(StepStatus.TIMEOUT, "slow"), kind=StepKind.TAILOR)
    result = await rig.loop.run(rig.request, rig.metered)
    assert result.provenance.stop_reason is LoopStopReason.ERROR
    assert result.provenance.chosen_iteration == 1


async def test_tailor_failure_with_nothing_usable_is_retried_later(
    tmp_path: Path, asha_fact_bank: FactBank, asha_contact: ContactInfo
) -> None:
    rig = _rig(tmp_path, asha_fact_bank, asha_contact, [])
    rig.fake.queue(StepResult.failed(StepStatus.ERROR, "boom"), kind=StepKind.TAILOR)
    with pytest.raises(RetryLater):
        await rig.loop.run(rig.request, rig.metered)


async def test_rejected_token_parks_the_job(
    tmp_path: Path, asha_fact_bank: FactBank, asha_contact: ContactInfo
) -> None:
    rig = _rig(tmp_path, asha_fact_bank, asha_contact, [])
    rejected = StepResult.failed(StepStatus.ERROR, f"{TOKEN_INVALID}: Invalid API key")
    rig.fake.queue(rejected, kind=StepKind.TAILOR)
    with pytest.raises(Parked) as info:
        await rig.loop.run(rig.request, rig.metered)
    assert info.value.reason is ParkReason.TOKEN_INVALID


async def test_kill_switch_mid_loop_stops_without_more_model_calls(
    tmp_path: Path, asha_fact_bank: FactBank, asha_contact: ContactInfo
) -> None:
    rig = _rig(tmp_path, asha_fact_bank, asha_contact, [report(60.0, missing_in_master=["SQL"])])
    _queue_round(rig.fake, evaluation=60.0)
    _queue_round(rig.fake, evaluation=95.0)

    async def guard() -> None:
        if await rig.policy.kill_switch.is_engaged("asha"):
            raise KillSwitchEngaged("test")

    class EngagingEvaluator(ScriptedEvaluator):
        """Grades, then an admin pulls the kill switch."""

        async def evaluate(
            self, resume: TailoredResume, jd: JdExtraction, driver: BrainDriver
        ) -> EvaluationReport:
            out = await super().evaluate(resume, jd, driver)
            await rig.policy.kill_switch.engage(member_id=None, reason="stop", actor="admin:test")
            return out

    rig.metered.guard = guard
    loop = AtsLoop(
        AtsLoopParts(
            tailorer=rig.tailorer,
            checker=LineChecker(),
            scorer=rig.scorer,
            renderer=rig.renderer,
            evaluator=EngagingEvaluator(),
        ),
        AtsLoopConfig(),
    )
    with pytest.raises(KillSwitchEngaged):
        await loop.run(rig.request, rig.metered)
    assert len(rig.fake.calls) == 2  # round 2's tailor step never reached the model


async def test_parse_check_failure_parks(
    tmp_path: Path, asha_fact_bank: FactBank, asha_contact: ContactInfo
) -> None:
    rig = _rig(tmp_path, asha_fact_bank, asha_contact, [report(95.0)], parse_ok=False)
    _queue_round(rig.fake, evaluation=95.0)
    with pytest.raises(Parked, match="parse check"):
        await rig.loop.run(rig.request, rig.metered)


async def test_replay_does_not_redo_finished_rounds(
    tmp_path: Path, asha_fact_bank: FactBank, asha_contact: ContactInfo
) -> None:
    scores = [report(60.0, missing_in_master=["SQL"]), report(95.0)]
    rig = _rig(tmp_path, asha_fact_bank, asha_contact, scores)
    _queue_round(rig.fake, evaluation=60.0)
    _queue_round(rig.fake, evaluation=95.0)
    checkpoints: dict[str, JsonDict] = {}
    runner = MemoryStepRunner(checkpoints)
    first = await rig.loop.run(rig.request, rig.metered, steps=runner)

    # A "restarted" workflow replays from the checkpoints: no model step, no render.
    again = _rig(tmp_path, asha_fact_bank, asha_contact, [])
    replay = MemoryStepRunner(runner.checkpoints)
    second = await again.loop.run(again.request, again.metered, steps=replay)

    assert second.provenance == first.provenance
    assert again.fake.calls == []
    assert again.renderer.rendered == []
    assert replay.replayed == ["ats_round_1", "ats_round_2", "ats_render"]
