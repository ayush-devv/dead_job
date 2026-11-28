"""Contract tests for profile, fact bank, tailoring and provenance (C3, C10, ON2, ON11, BF13)."""

from __future__ import annotations

import pytest
from pydantic import JsonValue, ValidationError

from snoozehire.contracts.driver import BrainDriver, FakeDriver, StepKind, StepResult, StepSpec
from snoozehire.contracts.resume import (
    EvaluationReport,
    FabricationCheck,
    FabricationViolation,
    FabricationViolationKind,
    FactBank,
    IterationRecord,
    JdExtraction,
    LoopStopReason,
    OutputFormat,
    Profile,
    Provenance,
    ResumeArtifact,
    ResumeSection,
    ScoreReport,
    TailoredLine,
    TailoredResume,
    Tailorer,
    TailorRequest,
)

SHA = "a" * 64


def _resume(iteration: int = 1) -> TailoredResume:
    return TailoredResume(
        member_id="asha",
        fact_bank_version=1,
        iteration=iteration,
        sections=[
            ResumeSection(
                name="Experience",
                lines=[
                    TailoredLine(
                        text="Built a FastAPI service handling 2,000 requests per second",
                        fact_ids=["bullet-1"],
                    )
                ],
            ),
            ResumeSection(
                name="Skills",
                lines=[
                    TailoredLine(text="Python, FastAPI", fact_ids=["skill-python", "skill-fastapi"])
                ],
            ),
        ],
    )


def test_fact_bank_lookup_and_skills(asha_fact_bank: FactBank) -> None:
    assert asha_fact_bank.get("bullet-1") is not None
    assert asha_fact_bank.get("missing") is None
    assert {"python", "fastapi", "postgresql", "sql"} <= asha_fact_bank.skills()
    assert "role-1" in asha_fact_bank.ids


def test_fact_bank_rejects_duplicate_ids(asha_fact_bank: FactBank) -> None:
    items = [*asha_fact_bank.items, asha_fact_bank.items[0]]
    with pytest.raises(ValidationError, match="duplicate"):
        FactBank(member_id="asha", version=2, items=items)


def test_every_tailored_line_cites_facts(asha_fact_bank: FactBank) -> None:
    resume = _resume()
    assert resume.cited_fact_ids() <= asha_fact_bank.ids
    assert "Experience" in resume.plain_text()
    with pytest.raises(ValidationError):
        TailoredLine(text="Expert in Kubernetes", fact_ids=[])


def test_fabrication_check_consistency() -> None:
    FabricationCheck(passed=True)
    violation = FabricationViolation(
        kind=FabricationViolationKind.NEW_SKILL, line="Kubernetes expert"
    )
    FabricationCheck(passed=False, violations=[violation])
    with pytest.raises(ValidationError):
        FabricationCheck(passed=True, violations=[violation])
    with pytest.raises(ValidationError):
        FabricationCheck(passed=False)


def test_score_bounds() -> None:
    with pytest.raises(ValidationError):
        ScoreReport(total=101)
    with pytest.raises(ValidationError):
        EvaluationReport(score=-1)


def test_jd_years_order() -> None:
    with pytest.raises(ValidationError):
        JdExtraction(title="SDE", company="Acme", years_min=5, years_max=2)


def test_work_authorization_lookup(asha_profile: Profile) -> None:
    auth = asha_profile.authorization_for("in")
    assert auth is not None
    assert not auth.needs_sponsorship
    assert asha_profile.authorization_for("US") is None


def test_provenance_chosen_iteration_must_exist() -> None:
    record = IterationRecord(
        iteration=1,
        resume=_resume(),
        ats=ScoreReport(total=82.0, missing_in_master=["PostgreSQL"]),
        fabrication=FabricationCheck(passed=True),
        combined_score=82.0,
    )
    artifact = ResumeArtifact(
        path="resumes/opp-1.pdf", sha256=SHA, format=OutputFormat.PDF, page_count=1
    )
    base: dict[str, object] = {
        "member_id": "asha",
        "opportunity_id": "opp-1",
        "fact_bank_version": 1,
        "jd_sha256": SHA,
        "iterations": [record],
        "stop_reason": LoopStopReason.MAX_ITERATIONS,
        "artifact": artifact,
    }
    assert Provenance.model_validate(base | {"chosen_iteration": 1}).chosen_iteration == 1
    with pytest.raises(ValidationError, match="chosen_iteration"):
        Provenance.model_validate(base | {"chosen_iteration": 2})


async def test_tailorer_protocol_with_fake_driver(asha_fact_bank: FactBank) -> None:
    class SimpleTailorer:
        async def tailor(self, request: TailorRequest, driver: BrainDriver) -> TailoredResume:
            spec = StepSpec(
                kind=StepKind.TAILOR,
                name="tailor.test",
                member_id=request.member_id,
                instructions="Tailor using fact-bank items only.",
                input={"fact_ids": list[JsonValue](sorted(request.fact_bank.ids))},
                output_schema=StepSpec.schema_for(TailoredResume),
            )
            return (await driver.run(spec)).parse(TailoredResume)

    tailorer: Tailorer = SimpleTailorer()
    driver = FakeDriver([StepResult.ok(_resume())])
    request = TailorRequest(
        member_id="asha",
        fact_bank=asha_fact_bank,
        jd=JdExtraction(title="Backend Engineer II", company="Acme", required_skills=["Python"]),
        iteration=1,
    )
    resume = await tailorer.tailor(request, driver)
    assert resume.cited_fact_ids() <= asha_fact_bank.ids
    driver.assert_exhausted()
