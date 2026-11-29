"""Track choice (C2), tailoring (C3), evaluation (C4), cover letters (C9), retry inputs (BF18)."""

from __future__ import annotations

import pytest

from snoozehire.contracts.driver import FakeDriver, ModelTier, StepKind, StepResult, Usage
from snoozehire.contracts.errors import BudgetExceeded, InvalidStepOutput, MemberScopeViolation
from snoozehire.contracts.resume import (
    EvaluationReport,
    Evaluator,
    FactBank,
    JdExtraction,
    ResumeSection,
    ResumeTrack,
    RubricItem,
    Tailorer,
    TailorRequest,
)
from snoozehire.scoring import DeterministicAtsScorer
from snoozehire.tailoring import (
    COVER_LETTER_STEP,
    EVALUATE_STEP,
    TAILOR_STEP,
    Criterion,
    FactBankTailorer,
    LlmCoverLetterWriter,
    LlmEvaluator,
    LlmTailorer,
    MachineFabricationChecker,
    cover_letter_checker,
    master_request,
    next_request,
    normalise_evaluation,
    select_track,
)
from snoozehire.tailoring.tailor import TailorOutput, format_period
from snoozehire.tailoring.tracks import order_by_track

from .conftest import TODAY, line, rich_bank, truthful_resume


@pytest.fixture
def request_(bank: FactBank, jd: JdExtraction) -> TailorRequest:
    return TailorRequest(
        member_id="asha", opportunity_id="opp-1", fact_bank=bank, jd=jd, iteration=1
    )


# --------------------------------------------------------------------------- tracks


TRACKS = [
    ResumeTrack(
        id="backend",
        name="Backend",
        include_keywords=["Python", "PostgreSQL", "Backend"],
        default=True,
    ),
    ResumeTrack(id="ai", name="AI", include_keywords=["PyTorch", "Machine Learning", "LLM"]),
    ResumeTrack(
        id="frontend", name="Frontend", include_keywords=["React"], exclude_keywords=["Kubernetes"]
    ),
]


def test_select_track_picks_best_match(jd: JdExtraction) -> None:
    choice = select_track(TRACKS, jd)
    assert choice.track is not None
    assert choice.track.id == "backend"
    assert "frontend" in choice.excluded
    assert choice.scores["backend"] > choice.scores["ai"]


def test_select_track_ai_jd() -> None:
    jd = JdExtraction(title="ML Engineer", company="Acme", required_skills=["PyTorch", "LLM"])
    choice = select_track(TRACKS, jd)
    assert choice.track is not None
    assert choice.track.id == "ai"


def test_select_track_no_match_goes_to_default() -> None:
    jd = JdExtraction(title="Engineer", company="Acme", required_skills=["COBOL"])
    choice = select_track(TRACKS, jd)
    assert choice.track is not None
    assert choice.track.id == "backend"


def test_select_track_none_eligible() -> None:
    jd = JdExtraction(title="Engineer", company="Acme", required_skills=["Kubernetes"])
    only_frontend = [TRACKS[2]]
    assert select_track(only_frontend, jd).track is None
    assert select_track([], jd).track is None


def test_order_by_track_prefers_track_facts_then_jd_relevance(
    bank: FactBank, jd: JdExtraction
) -> None:
    track = ResumeTrack(id="t", name="T", fact_ids=["bullet-4"])
    ordered = [i.id for i in order_by_track(bank.items, track, jd)]
    assert ordered[0] == "bullet-4"
    assert ordered.index("bullet-1") < ordered.index("summary-1")


# --------------------------------------------------------------------------- deterministic tailor


async def test_fact_bank_tailorer_is_truthful_and_ordered(
    request_: TailorRequest, fake_driver: FakeDriver
) -> None:
    tailorer = FactBankTailorer()
    assert isinstance(tailorer, Tailorer)
    resume = await tailorer.tailor(request_, fake_driver)
    assert fake_driver.calls == []
    assert [s.name for s in resume.sections] == [
        "Summary",
        "Experience",
        "Projects",
        "Education",
        "Skills",
    ]
    experience = [ln.text for ln in resume.sections[1].lines]
    assert experience[0] == "Software Engineer, Example Corp | Jul 2022 - Present"
    assert experience.index("Software Engineering Intern, Sample Labs | Jan 2021 - Jun 2021") > 2
    assert resume.fact_bank_version == 1
    assert resume.opportunity_id == "opp-1"
    assert "Kubernetes" in resume.target_keywords
    check = MachineFabricationChecker(reference_date=TODAY).check(resume, request_.fact_bank)
    assert check.passed, check.violations


def test_master_resume_without_jd(bank: FactBank) -> None:
    resume = FactBankTailorer().build(master_request(bank))
    assert resume.sections[-1].name == "Skills"
    assert MachineFabricationChecker(reference_date=TODAY).check(resume, bank).passed


def test_fact_bank_tailorer_member_scope(bank: FactBank, jd: JdExtraction) -> None:
    request = TailorRequest(member_id="someone", fact_bank=bank, jd=jd, iteration=1)
    with pytest.raises(MemberScopeViolation):
        FactBankTailorer().build(request)


@pytest.mark.parametrize(
    ("start", "end", "text"),
    [
        ("2022-07", "present", "Jul 2022 - Present"),
        ("2017", "2021", "2017 - 2021"),
        (None, None, ""),
        ("2020-01", None, "Jan 2020 - Present"),
        (None, "2019", "2019"),
    ],
)
def test_format_period(start: str | None, end: str | None, text: str) -> None:
    assert format_period(start, end) == text


# --------------------------------------------------------------------------- model tailor


def tailor_output() -> TailorOutput:
    resume = truthful_resume()
    return TailorOutput(sections=resume.sections)


async def test_llm_tailorer_builds_resume_from_request_not_model(
    request_: TailorRequest, fake_driver: FakeDriver
) -> None:
    fake_driver.queue(
        StepResult.ok(tailor_output(), usage=Usage(turns=1, output_tokens=1500)),
        kind=StepKind.TAILOR,
    )
    tailorer = LlmTailorer()
    assert isinstance(tailorer, Tailorer)
    resume = await tailorer.tailor(request_, fake_driver)
    assert resume.member_id == "asha"
    assert resume.opportunity_id == "opp-1"
    assert resume.iteration == 1
    assert resume.fact_bank_version == request_.fact_bank.version
    assert tailorer.last_usage.output_tokens == 1500
    spec = fake_driver.calls[0]
    assert spec.name == TAILOR_STEP
    assert spec.tools == []
    assert spec.model_tier is ModelTier.STRONG
    assert {"jd", "previous", "feedback"} <= set(spec.untrusted_keys)
    facts = spec.input["facts"]
    assert isinstance(facts, list)
    assert all(isinstance(f, dict) and "source" not in f for f in facts)


async def test_llm_tailor_output_cannot_smuggle_member_fields(
    request_: TailorRequest, fake_driver: FakeDriver
) -> None:
    payload = tailor_output().model_dump(mode="json")
    payload["member_id"] = "someone-else"
    fake_driver.queue(StepResult.ok(payload))
    # The narrow output schema forbids extra fields, so the model cannot set the member.
    with pytest.raises(InvalidStepOutput):
        await LlmTailorer().tailor(request_, fake_driver)
    lenient = FakeDriver(validate_output=False)
    lenient.queue(StepResult.ok(payload))
    with pytest.raises(InvalidStepOutput):
        await LlmTailorer().tailor(request_, lenient)


async def test_llm_tailor_fabrication_is_caught_downstream(
    request_: TailorRequest, fake_driver: FakeDriver
) -> None:
    sections = [
        ResumeSection(
            name="Experience",
            lines=[
                line(
                    "Built Kubernetes operators for a FastAPI service handling 2,000 requests per second",
                    "bullet-1",
                )
            ],
        )
    ]
    fake_driver.queue(StepResult.ok(TailorOutput(sections=sections)))
    resume = await LlmTailorer().tailor(request_, fake_driver)
    assert (
        not MachineFabricationChecker(reference_date=TODAY).check(resume, request_.fact_bank).passed
    )


async def test_llm_tailor_turn_budget(request_: TailorRequest, fake_driver: FakeDriver) -> None:
    fake_driver.queue(StepResult.ok(tailor_output(), usage=Usage(turns=50)))
    with pytest.raises(BudgetExceeded):
        await LlmTailorer().tailor(request_, fake_driver)


def test_llm_tailor_member_scope(bank: FactBank, jd: JdExtraction) -> None:
    with pytest.raises(MemberScopeViolation):
        LlmTailorer().spec(TailorRequest(member_id="other", fact_bank=bank, jd=jd, iteration=1))


# --------------------------------------------------------------------------- retry inputs


def test_next_request_targets_only_master_keywords(
    request_: TailorRequest, bank: FactBank, jd: JdExtraction
) -> None:
    resume = FactBankTailorer().build(request_)
    report = DeterministicAtsScorer(reference_year=2026).score("Experience\nPython", jd, bank)
    fabrication = MachineFabricationChecker(reference_date=TODAY).check(
        resume.model_copy(
            update={
                "sections": [
                    ResumeSection(
                        name="Experience", lines=[line("Built Kafka pipelines", "bullet-1")]
                    )
                ]
            }
        ),
        bank,
    )
    evaluation = EvaluationReport(score=60, concerns=["No evidence of Kubernetes"])
    follow_up = next_request(request_, resume, report, fabrication, evaluation)
    assert follow_up.iteration == 2
    assert follow_up.previous == resume
    assert "Kubernetes" not in follow_up.target_keywords
    assert set(follow_up.target_keywords) == set(report.missing_in_master)
    assert "fabrication check" in follow_up.feedback
    assert "No evidence of Kubernetes" in follow_up.feedback


# --------------------------------------------------------------------------- evaluator


def evaluation_output(**scores: float) -> EvaluationReport:
    return EvaluationReport(
        score=100,
        rubric=[
            RubricItem(name=k, score=v, max_score=100, comment="ok") for k, v in scores.items()
        ],
        summary="Solid backend profile.",
        concerns=["No Kubernetes"],
    )


async def test_evaluator_is_independent_of_the_tailor(
    request_: TailorRequest, fake_driver: FakeDriver
) -> None:
    previous = truthful_resume()
    request = request_.model_copy(
        update={"previous": previous, "feedback": "SECRET TAILOR FEEDBACK"}
    )
    fake_driver.queue(StepResult.ok(tailor_output()), kind=StepKind.TAILOR)
    fake_driver.queue(
        StepResult.ok(evaluation_output(must_have_coverage=25)), kind=StepKind.EVALUATE
    )
    resume = await LlmTailorer().tailor(request, fake_driver)
    evaluator = LlmEvaluator()
    assert isinstance(evaluator, Evaluator)
    await evaluator.evaluate(resume, request.jd, fake_driver)
    tailor_spec, eval_spec = fake_driver.calls
    assert eval_spec.name == EVALUATE_STEP
    assert eval_spec.name != tailor_spec.name
    assert eval_spec.tools == []
    assert set(eval_spec.input) == {"resume_text", "jd", "rubric"}
    assert "SECRET TAILOR FEEDBACK" not in str(eval_spec.input)
    assert "facts" not in eval_spec.input
    assert eval_spec.instructions != tailor_spec.instructions


async def test_evaluator_score_is_recomputed_and_clamped(fake_driver: FakeDriver) -> None:
    fake_driver.queue(
        StepResult.ok(evaluation_output(must_have_coverage=99, relevance=10, impact=20, bogus=50))
    )
    report = await LlmEvaluator().evaluate(
        truthful_resume(), JdExtraction(title="E", company="A"), fake_driver
    )
    by_name = {i.name: i for i in report.rubric}
    assert by_name["must_have_coverage"].score == 30
    assert by_name["must_have_coverage"].max_score == 30
    assert by_name["clarity"].comment == "not graded"
    assert "bogus" not in by_name
    assert report.score == pytest.approx(60.0)
    assert report.concerns == ["No Kubernetes"]


def test_normalise_evaluation_custom_rubric() -> None:
    rubric = [Criterion("fit", 10, "fit")]
    report = normalise_evaluation(
        EvaluationReport(score=1, rubric=[RubricItem(name="fit", score=5, max_score=10)]), rubric
    )
    assert report.score == 50
    with pytest.raises(ValueError, match="rubric"):
        LlmEvaluator(rubric=[])


# --------------------------------------------------------------------------- cover letters


async def test_cover_letter_is_cited_and_checked(
    request_: TailorRequest, fake_driver: FakeDriver
) -> None:
    letter = TailorOutput(
        sections=[
            ResumeSection(
                name="anything",
                lines=[
                    line(
                        "Dear Acme Careers Testbed hiring team, I would love to join as a Backend Engineer II.",
                        "summary-1",
                    ),
                    line(
                        "I built a FastAPI service handling 2,000 requests per second.", "bullet-1"
                    ),
                    line(
                        "I also cut PostgreSQL query latency by 40% with better indexes.",
                        "bullet-2",
                    ),
                ],
            )
        ]
    )
    fake_driver.queue(StepResult.ok(letter), kind=StepKind.COVER_LETTER)
    writer = LlmCoverLetterWriter()
    result = await writer.write(request_, fake_driver)
    assert [s.name for s in result.sections] == ["Cover letter"]
    spec = fake_driver.calls[0]
    assert spec.name == COVER_LETTER_STEP
    assert spec.tools == []
    checker = cover_letter_checker(request_.jd, reference_date=TODAY)
    check = checker.check(result, request_.fact_bank)
    assert check.passed, check.violations


async def test_cover_letter_invented_claims_fail(
    request_: TailorRequest, fake_driver: FakeDriver
) -> None:
    letter = TailorOutput(
        sections=[
            ResumeSection(
                name="x",
                lines=[
                    line(
                        "I have 9 years of Kubernetes experience as a senior engineer.", "summary-1"
                    )
                ],
            )
        ]
    )
    fake_driver.queue(StepResult.ok(letter))
    result = await LlmCoverLetterWriter().write(
        request_, fake_driver, question="Why do you want to join us?"
    )
    assert result.sections[0].name == "Why us"
    check = cover_letter_checker(request_.jd, reference_date=TODAY).check(
        result, request_.fact_bank
    )
    kinds = {v.kind.value for v in check.violations}
    assert {"new_skill", "new_metric", "new_title"} <= kinds


def test_cover_letter_member_scope(jd: JdExtraction) -> None:
    request = TailorRequest(member_id="other", fact_bank=rich_bank(), jd=jd, iteration=1)
    with pytest.raises(MemberScopeViolation):
        LlmCoverLetterWriter().spec(request)
