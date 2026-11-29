"""Shared fixtures for the resume module tests (profile, tailoring, scoring, render).

Everything uses the synthetic persona Asha Test and fictional companies.
"""

from __future__ import annotations

from datetime import date
from pathlib import Path

import pytest

from snoozehire.contracts.jobs import WorkMode
from snoozehire.contracts.resume import (
    FactBank,
    FactBankItem,
    FactKind,
    FactSource,
    ImportFormat,
    JdExtraction,
    Level,
    ResumeSection,
    TailoredLine,
    TailoredResume,
)

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "resume"
TODAY = date(2026, 11, 29)


@pytest.fixture
def fixtures_dir() -> Path:
    """The resume fixture directory."""
    return FIXTURES


def fact(fid: str, kind: FactKind, text: str, **extra: object) -> FactBankItem:
    """Build one fact with a Markdown source."""
    source = FactSource(file_name="asha_test_resume.md", format=ImportFormat.MARKDOWN)
    return FactBankItem.model_validate(
        {"id": fid, "kind": kind, "text": text, "source": source, **extra}
    )


def rich_bank(member_id: str = "asha", version: int = 1) -> FactBank:
    """Asha's fuller fact bank: two roles, bullets, skills, education and a project."""
    return FactBank(
        member_id=member_id,
        version=version,
        items=[
            fact("summary-1", FactKind.SUMMARY, "Backend engineer focused on Python APIs"),
            fact(
                "role-1",
                FactKind.ROLE,
                "Software Engineer, Example Corp",
                start="2022-07",
                end="present",
                locked=True,
            ),
            fact(
                "bullet-1",
                FactKind.BULLET,
                "Built a FastAPI service handling 2,000 requests per second",
                parent_id="role-1",
                skills=["Python", "FastAPI"],
            ),
            fact(
                "bullet-2",
                FactKind.BULLET,
                "Cut PostgreSQL query latency by 40% with better indexes",
                parent_id="role-1",
                skills=["PostgreSQL", "SQL"],
            ),
            fact(
                "bullet-3",
                FactKind.BULLET,
                "Containerised five services with Docker and deployed them on AWS",
                parent_id="role-1",
                skills=["Docker", "AWS"],
            ),
            fact(
                "role-2",
                FactKind.ROLE,
                "Software Engineering Intern, Sample Labs",
                start="2021-01",
                end="2021-06",
                locked=True,
            ),
            fact(
                "bullet-4",
                FactKind.BULLET,
                "Wrote pytest suites that raised test coverage to 85%",
                parent_id="role-2",
                skills=["pytest", "Python"],
            ),
            fact("skill-python", FactKind.SKILL, "Python", years=4.0),
            fact("skill-fastapi", FactKind.SKILL, "FastAPI", years=2.5),
            fact("skill-postgres", FactKind.SKILL, "PostgreSQL", years=3.0),
            fact("skill-docker", FactKind.SKILL, "Docker"),
            fact("skill-aws", FactKind.SKILL, "AWS"),
            fact("skill-redis", FactKind.SKILL, "Redis"),
            fact(
                "edu-1",
                FactKind.EDUCATION,
                "B.Tech in Computer Science, Example University",
                start="2017",
                end="2021",
                locked=True,
            ),
            fact(
                "project-1",
                FactKind.PROJECT,
                "Open-source rate limiter library for FastAPI apps",
                skills=["FastAPI", "Redis"],
            ),
        ],
    )


@pytest.fixture
def bank() -> FactBank:
    """Asha's fuller fact bank."""
    return rich_bank()


@pytest.fixture
def jd() -> JdExtraction:
    """A backend JD that wants Python, FastAPI, PostgreSQL, Kubernetes and Kafka."""
    return JdExtraction(
        title="Backend Engineer II",
        company="Acme Careers Testbed",
        level=Level.SDE_2,
        years_min=2,
        required_skills=["Python", "FastAPI", "PostgreSQL", "Kubernetes"],
        nice_to_have_skills=["Redis", "Kafka"],
        keywords=["microservices", "Docker"],
        locations=["Pune"],
        work_mode=WorkMode.HYBRID,
    )


def line(text: str, *ids: str) -> TailoredLine:
    """One tailored line citing ``ids``."""
    return TailoredLine(text=text, fact_ids=list(ids))


def resume_from(
    sections: dict[str, list[TailoredLine]],
    *,
    member_id: str = "asha",
    version: int = 1,
    iteration: int = 1,
    target_keywords: list[str] | None = None,
) -> TailoredResume:
    """Build a tailored resume from ``{section name: lines}``."""
    return TailoredResume(
        member_id=member_id,
        fact_bank_version=version,
        iteration=iteration,
        sections=[ResumeSection(name=name, lines=lines) for name, lines in sections.items()],
        target_keywords=target_keywords or [],
    )


def truthful_resume(iteration: int = 1) -> TailoredResume:
    """A resume that only rewords and reorders Asha's facts."""
    return resume_from(
        {
            "Summary": [line("Backend engineer focused on Python APIs", "summary-1")],
            "Experience": [
                line("Software Engineer, Example Corp | Jul 2022 - Present", "role-1"),
                line("Built a FastAPI service that handles 2,000 requests per second", "bullet-1"),
                line("Cut PostgreSQL query latency by 40% using better indexes", "bullet-2"),
                line(
                    "Containerised five services with Docker and deployed them to AWS", "bullet-3"
                ),
                line("Software Engineering Intern, Sample Labs | Jan 2021 - Jun 2021", "role-2"),
                line("Wrote pytest suites that raised test coverage to 85%", "bullet-4"),
            ],
            "Education": [
                line("B.Tech in Computer Science, Example University | 2017 - 2021", "edu-1")
            ],
            "Skills": [
                line(
                    "Languages and tools: Python, FastAPI, PostgreSQL, Docker, AWS, Redis",
                    "skill-python",
                    "skill-fastapi",
                    "skill-postgres",
                    "skill-docker",
                    "skill-aws",
                    "skill-redis",
                )
            ],
        },
        iteration=iteration,
    )


@pytest.fixture
def good_resume() -> TailoredResume:
    """A truthful tailored resume."""
    return truthful_resume()
