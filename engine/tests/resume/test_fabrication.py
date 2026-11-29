"""The machine fabrication check (C3, BF8, QA1): the Stage-3 exit test lives here."""

from __future__ import annotations

import pytest

from snoozehire.contracts.errors import FabricationDetected, MemberScopeViolation
from snoozehire.contracts.resume import (
    FabricationChecker,
    FabricationViolationKind,
    FactBank,
    TailoredResume,
)
from snoozehire.tailoring.fabrication import (
    MachineFabricationChecker,
    ensure_truthful,
    extract_numbers,
    violation_feedback,
)

from .conftest import TODAY, line, resume_from, rich_bank

K = FabricationViolationKind


@pytest.fixture
def checker() -> MachineFabricationChecker:
    return MachineFabricationChecker(reference_date=TODAY)


def kinds(checker: MachineFabricationChecker, resume: TailoredResume, bank: FactBank) -> set[K]:
    return {v.kind for v in checker.check(resume, bank).violations}


def test_implements_protocol(checker: MachineFabricationChecker) -> None:
    assert isinstance(checker, FabricationChecker)


def test_truthful_resume_passes(
    checker: MachineFabricationChecker, good_resume: TailoredResume, bank: FactBank
) -> None:
    result = checker.check(good_resume, bank)
    assert result.passed, result.violations


def test_invented_skill_is_blocked(checker: MachineFabricationChecker, bank: FactBank) -> None:
    """Stage-3 exit: the fabrication check blocks an invented skill."""
    resume = resume_from(
        {
            "Experience": [
                line(
                    "Built a FastAPI service on Kubernetes handling 2,000 requests per second",
                    "bullet-1",
                )
            ]
        }
    )
    result = checker.check(resume, bank)
    assert not result.passed
    assert any(v.kind is K.NEW_SKILL and "kubernetes" in v.detail for v in result.violations)
    with pytest.raises(FabricationDetected):
        ensure_truthful(resume, bank, checker)


def test_invented_skill_in_skills_list_is_blocked(
    checker: MachineFabricationChecker, bank: FactBank
) -> None:
    resume = resume_from(
        {"Skills": [line("Python, FastAPI, Kafka", "skill-python", "skill-fastapi")]}
    )
    assert K.NEW_SKILL in kinds(checker, resume, bank)


def test_ambiguous_jd_skill_is_caught_when_it_is_a_target(
    checker: MachineFabricationChecker, bank: FactBank
) -> None:
    resume = resume_from(
        {
            "Experience": [
                line("Built a FastAPI service in Go handling 2,000 requests per second", "bullet-1")
            ]
        },
        target_keywords=["Go"],
    )
    assert K.NEW_SKILL in kinds(checker, resume, bank)


def test_skill_from_another_fact_is_not_enough(
    checker: MachineFabricationChecker, bank: FactBank
) -> None:
    # Redis is in the bank, but not in bullet-2, which this line cites.
    resume = resume_from(
        {
            "Experience": [
                line(
                    "Cut PostgreSQL query latency by 40% with Redis and better indexes", "bullet-2"
                )
            ]
        }
    )
    assert K.NEW_SKILL in kinds(checker, resume, bank)


@pytest.mark.parametrize(
    "text",
    [
        "Built a FastAPI service handling 5,000 requests per second",
        "Built a FastAPI service handling 2,000 requests per second, 3x faster",
    ],
)
def test_invented_metric_is_blocked(
    checker: MachineFabricationChecker, bank: FactBank, text: str
) -> None:
    assert K.NEW_METRIC in kinds(
        checker, resume_from({"Experience": [line(text, "bullet-1")]}), bank
    )


def test_rescaled_metric_is_allowed(checker: MachineFabricationChecker, bank: FactBank) -> None:
    resume = resume_from(
        {
            "Experience": [
                line("Built a FastAPI service handling 2k requests per second", "bullet-1")
            ]
        }
    )
    assert checker.check(resume, bank).passed


def test_years_of_skill_and_role_duration_are_truthful_numbers(
    checker: MachineFabricationChecker, bank: FactBank
) -> None:
    resume = resume_from(
        {
            "Summary": [
                line("Python (4 years)", "skill-python"),
                line("FastAPI for 2.5 years", "skill-fastapi"),
                line("Software Engineer, Example Corp for 4 years", "role-1"),
            ]
        }
    )
    result = checker.check(resume, bank)
    assert result.passed, result.violations


def test_inflated_years_are_blocked(checker: MachineFabricationChecker, bank: FactBank) -> None:
    resume = resume_from({"Summary": [line("Python (7 years)", "skill-python")]})
    assert K.NEW_METRIC in kinds(checker, resume, bank)


def test_short_role_header_with_dates_is_mapped(checker: MachineFabricationChecker) -> None:
    bank = FactBank.model_validate(
        {
            "member_id": "asha",
            "version": 1,
            "items": [
                {
                    "id": "role-x",
                    "kind": "role",
                    "text": "SDE, Acme",
                    "start": "2022-07",
                    "end": "present",
                    "locked": True,
                    "source": {"file_name": "r.md", "format": "markdown"},
                }
            ],
        }
    )
    resume = resume_from({"Experience": [line("SDE, Acme | Jul 2022 - Present", "role-x")]})
    result = checker.check(resume, bank)
    assert result.passed, result.violations


def test_invented_date_is_blocked(checker: MachineFabricationChecker, bank: FactBank) -> None:
    resume = resume_from(
        {"Experience": [line("Software Engineer, Example Corp | Jan 2020 - Present", "role-1")]}
    )
    assert K.NEW_DATE in kinds(checker, resume, bank)
    edu = resume_from(
        {"Education": [line("B.Tech in Computer Science, Example University, 2016", "edu-1")]}
    )
    assert K.NEW_DATE in kinds(checker, edu, bank)


def test_invented_title_is_blocked(checker: MachineFabricationChecker, bank: FactBank) -> None:
    resume = resume_from(
        {
            "Experience": [
                line("Senior Software Engineer, Example Corp | Jul 2022 - Present", "role-1")
            ]
        }
    )
    found = kinds(checker, resume, bank)
    assert K.NEW_TITLE in found


def test_title_word_on_bullet_is_blocked(
    checker: MachineFabricationChecker, bank: FactBank
) -> None:
    resume = resume_from(
        {
            "Experience": [
                line(
                    "As tech lead, built a FastAPI service handling 2,000 requests per second",
                    "bullet-1",
                )
            ]
        }
    )
    assert K.NEW_TITLE in kinds(checker, resume, bank)


def test_altered_locked_fact_is_blocked(checker: MachineFabricationChecker, bank: FactBank) -> None:
    resume = resume_from(
        {"Experience": [line("Software Developer, Example Corp | Jul 2022 - Present", "role-1")]}
    )
    assert K.ALTERED_LOCKED_FACT in kinds(checker, resume, bank)


def test_banned_word_is_blocked(checker: MachineFabricationChecker, bank: FactBank) -> None:
    resume = resume_from(
        {
            "Experience": [
                line(
                    "Expert who built a world-class FastAPI service handling 2,000 requests per second",
                    "bullet-1",
                )
            ]
        }
    )
    violations = checker.check(resume, bank).violations
    assert {v.detail for v in violations if v.kind is K.BANNED_WORD} == {
        "uses 'expert'",
        "uses 'world class'",
    }


def test_banned_word_used_by_the_facts_is_allowed() -> None:
    bank = rich_bank()
    items = [*bank.items[:1], *bank.items[1:]]
    bank = bank.model_copy(
        update={
            "items": [
                *items,
                bank.items[0].model_copy(
                    update={
                        "id": "award-1",
                        "kind": "award",
                        "text": "Award winning hackathon entry",
                    }
                ),
            ]
        }
    )
    resume = resume_from({"Awards": [line("Award-winning hackathon entry", "award-1")]})
    assert MachineFabricationChecker(reference_date=TODAY).check(resume, bank).passed


def test_extra_banned_words() -> None:
    checker = MachineFabricationChecker(extra_banned=["passionate"], reference_date=TODAY)
    resume = resume_from(
        {"Summary": [line("Passionate backend engineer focused on Python APIs", "summary-1")]}
    )
    assert K.BANNED_WORD in kinds(checker, resume, rich_bank())


def test_unmapped_line_is_blocked(checker: MachineFabricationChecker, bank: FactBank) -> None:
    resume = resume_from(
        {"Experience": [line("Mentored twelve junior teammates across three offices", "bullet-1")]}
    )
    assert K.UNMAPPED_LINE in kinds(checker, resume, bank)


def test_unknown_fact_id_is_blocked(checker: MachineFabricationChecker, bank: FactBank) -> None:
    resume = resume_from({"Experience": [line("Built a FastAPI service", "bullet-99")]})
    assert kinds(checker, resume, bank) == {K.UNKNOWN_FACT_ID}


def test_fact_bank_version_mismatch_is_reported(
    checker: MachineFabricationChecker, good_resume: TailoredResume
) -> None:
    result = checker.check(good_resume, rich_bank(version=2))
    assert not result.passed
    assert result.violations[0].kind is K.UNKNOWN_FACT_ID


def test_heading_naming_unknown_skill_is_blocked(
    checker: MachineFabricationChecker, bank: FactBank
) -> None:
    resume = resume_from(
        {
            "Kubernetes Projects": [
                line("Open-source rate limiter library for FastAPI apps", "project-1")
            ]
        }
    )
    assert K.NEW_SKILL in kinds(checker, resume, bank)


def test_other_members_bank_is_refused(
    checker: MachineFabricationChecker, good_resume: TailoredResume
) -> None:
    with pytest.raises(MemberScopeViolation):
        checker.check(good_resume, rich_bank(member_id="someone-else"))


def test_allowed_words_for_cover_letters(bank: FactBank) -> None:
    letter = resume_from(
        {
            "Cover letter": [
                line(
                    "Dear Acme hiring team, I built a FastAPI service handling 2,000 requests per second",
                    "bullet-1",
                )
            ]
        }
    )
    strict = MachineFabricationChecker(reference_date=TODAY, min_overlap=0.7)
    assert not strict.check(letter, bank).passed
    lenient = MachineFabricationChecker(
        reference_date=TODAY, min_overlap=0.7, allowed_words=["dear", "acme", "hiring", "team"]
    )
    assert lenient.check(letter, bank).passed


def test_min_overlap_is_validated() -> None:
    with pytest.raises(ValueError, match="min_overlap"):
        MachineFabricationChecker(min_overlap=1.5)


def test_violation_feedback_and_limit(checker: MachineFabricationChecker, bank: FactBank) -> None:
    resume = resume_from(
        {"Experience": [line(f"Built a Kafka service number {i}", "bullet-1") for i in range(5)]}
    )
    check = checker.check(resume, bank)
    feedback = violation_feedback(check, limit=2)
    assert feedback.startswith("The previous draft failed")
    assert "more" in feedback
    assert violation_feedback(checker.check(resume_from({}), bank)) == ""


def test_extract_numbers() -> None:
    assert extract_numbers(
        "Cut latency 40% and served 2k users, 3x faster, $1.5M saved in 2023"
    ) == {
        ("percent", 40.0),
        ("plain", 2000.0),
        ("times", 3.0),
        ("plain", 1_500_000.0),
    }
    assert extract_numbers("2 lakhs and 1 crore") == {("plain", 200_000.0), ("plain", 10_000_000.0)}
