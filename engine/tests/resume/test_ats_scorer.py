"""The deterministic ATS scorer (C4, C7, BF18)."""

from __future__ import annotations

import pytest

from snoozehire.contracts.resume import FactBank, JdExtraction, Scorer, TailoredResume
from snoozehire.scoring import DEFAULT_WEIGHTS, SCORER_VERSION, DeterministicAtsScorer
from snoozehire.scoring.ats import find_date_ranges, find_headings, master_text

from .conftest import line, resume_from


@pytest.fixture
def scorer() -> DeterministicAtsScorer:
    return DeterministicAtsScorer(reference_year=2026)


def test_implements_scorer_protocol(scorer: DeterministicAtsScorer) -> None:
    assert isinstance(scorer, Scorer)


def test_scores_truthful_resume_and_lists_targets(
    scorer: DeterministicAtsScorer, good_resume: TailoredResume, jd: JdExtraction, bank: FactBank
) -> None:
    report = scorer.score(good_resume.plain_text(), jd, bank)
    assert 0 <= report.total <= 100
    assert set(report.components) == set(DEFAULT_WEIGHTS)
    assert report.scorer_version == SCORER_VERSION
    assert {"Python", "FastAPI", "PostgreSQL", "Redis", "Docker"} <= set(report.matched_keywords)
    assert "Kubernetes" in report.missing_keywords
    # Kubernetes and Kafka are nowhere in the bank: genuine gaps, never retry targets (C7).
    assert report.genuine_gaps == ["Kubernetes"]
    assert "Kafka" not in report.missing_in_master
    assert report.missing_in_master == []
    assert report.parse_ok


def test_missing_in_master_lists_truthful_retry_targets(
    scorer: DeterministicAtsScorer, jd: JdExtraction, bank: FactBank
) -> None:
    thin = resume_from(
        {
            "Experience": [
                line("Software Engineer, Example Corp | Jul 2022 - Present", "role-1"),
                line("Built a FastAPI service handling 2,000 requests per second", "bullet-1"),
            ],
            "Education": [line("B.Tech in Computer Science, Example University", "edu-1")],
            "Skills": [line("Python, FastAPI", "skill-python", "skill-fastapi")],
        }
    )
    report = scorer.score(thin.plain_text(), jd, bank)
    # PostgreSQL, Redis and Docker are in the bank but not on this resume (BF18).
    assert set(report.missing_in_master) == {"PostgreSQL", "Redis", "Docker"}
    assert set(report.genuine_gaps) == {"Kubernetes"}


def test_score_is_deterministic(
    scorer: DeterministicAtsScorer, good_resume: TailoredResume, jd: JdExtraction, bank: FactBank
) -> None:
    first = scorer.score(good_resume.plain_text(), jd, bank)
    second = DeterministicAtsScorer(reference_year=2026).score(good_resume.plain_text(), jd, bank)
    assert first == second


def test_more_keywords_score_higher(
    scorer: DeterministicAtsScorer, good_resume: TailoredResume, jd: JdExtraction, bank: FactBank
) -> None:
    thin = "Experience\nSoftware Engineer, Example Corp | Jul 2022 - Present\nPython"
    assert (
        scorer.score(good_resume.plain_text(), jd, bank).total > scorer.score(thin, jd, bank).total
    )


def test_synonyms_count_as_matches(scorer: DeterministicAtsScorer, bank: FactBank) -> None:
    jd = JdExtraction(title="Engineer", company="Acme", required_skills=["Kubernetes"])
    report = scorer.score("Skills\nK8s", jd, bank)
    assert report.matched_keywords == ["Kubernetes"]
    jd_syn = JdExtraction(
        title="Engineer", company="Acme", required_skills=["EKS"], synonyms={"eks": ["Amazon EKS"]}
    )
    assert scorer.score("Ran Amazon EKS clusters", jd_syn, bank).matched_keywords == ["EKS"]


def test_empty_resume_is_not_parse_ok(
    scorer: DeterministicAtsScorer, jd: JdExtraction, bank: FactBank
) -> None:
    report = scorer.score("   ", jd, bank)
    assert not report.parse_ok
    assert report.components["sections"] == 0
    assert report.components["dates"] == 0


def test_ligatures_flag_parse_problem(
    scorer: DeterministicAtsScorer, jd: JdExtraction, bank: FactBank
) -> None:
    assert not scorer.score("Experience\nE\ufb03cient services", jd, bank).parse_ok


def test_jd_without_skills_gives_full_keyword_component(
    scorer: DeterministicAtsScorer, bank: FactBank
) -> None:
    jd = JdExtraction(title="Engineer", company="Acme")
    report = scorer.score("Experience\nEngineer", jd, bank)
    assert report.components["keywords"] == 100
    assert report.components["skills"] == 100
    assert report.genuine_gaps == []


def test_title_component(scorer: DeterministicAtsScorer, bank: FactBank) -> None:
    jd = JdExtraction(title="Senior Backend Engineer", company="Acme")
    assert scorer.score("Backend Engineer at Example Corp", jd, bank).components["title"] == 100
    assert scorer.score("Data Analyst", jd, bank).components["title"] == 0


def test_custom_weights(bank: FactBank, jd: JdExtraction, good_resume: TailoredResume) -> None:
    only_keywords = DeterministicAtsScorer({"skills": 0, "title": 0, "sections": 0, "dates": 0})
    report = only_keywords.score(good_resume.plain_text(), jd, bank)
    assert report.weights["keywords"] == 1.0
    assert report.total == pytest.approx(report.components["keywords"], abs=0.1)


@pytest.mark.parametrize(
    "weights", [{"bogus": 1.0}, {"keywords": -1.0}, dict.fromkeys(DEFAULT_WEIGHTS, 0.0)]
)
def test_bad_weights_are_refused(weights: dict[str, float]) -> None:
    with pytest.raises(ValueError, match=r"weight|component"):
        DeterministicAtsScorer(weights)


def test_find_date_ranges_styles_and_validity() -> None:
    ranges = find_date_ranges(
        "Jul 2022 - Present\n2019 \u2013 2021\n03/2018 to 05/2019\n2023-01 - 2022-12"
    )
    assert [r.style for r in ranges] == ["month-name", "year", "numeric", "iso"]
    assert ranges[0].end is None
    assert [r.is_valid(2026) for r in ranges] == [True, True, True, False]
    assert not find_date_ranges("2031 - 2032")[0].is_valid(2026)


def test_mixed_date_styles_cost_points(scorer: DeterministicAtsScorer, bank: FactBank) -> None:
    jd = JdExtraction(title="Engineer", company="Acme")
    same = scorer.score("Jul 2022 - Present\nJan 2021 - Jun 2021", jd, bank)
    mixed = scorer.score("Jul 2022 - Present\n2019 - 2021", jd, bank)
    assert same.components["dates"] == 100
    assert mixed.components["dates"] == 90


def test_find_headings() -> None:
    text = (
        "## Work Experience\nstuff\nTECHNICAL SKILLS:\nEducation\nA very long line about experience"
    )
    assert find_headings(text) == {"experience", "skills", "education"}


def test_master_text_includes_skills(bank: FactBank) -> None:
    assert "redis" in master_text(bank)
