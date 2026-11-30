"""Small stand-ins for the resume module's protocols, for spine tests.

The tailorer and evaluator go through the driver (so usage reaches the T7 budget);
their outputs are scripted on a :class:`FakeDriver`. The scorer is scripted per round.
"""

from __future__ import annotations

import hashlib
from collections import deque
from collections.abc import Iterable, Sequence
from pathlib import Path

from snoozehire.contracts.driver import BrainDriver, StepKind, StepResult, StepSpec, Usage
from snoozehire.contracts.jobs import JobPosting
from snoozehire.contracts.resume import (
    ContactInfo,
    EvaluationReport,
    FabricationCheck,
    FabricationViolation,
    FabricationViolationKind,
    FactBank,
    JdExtraction,
    OutputFormat,
    ParseCheck,
    ResumeArtifact,
    ResumeSection,
    ScoreReport,
    TailoredLine,
    TailoredResume,
    TailorRequest,
)

__all__ = [
    "INVENTED",
    "DriverJdExtractor",
    "DriverTailorer",
    "FileRenderer",
    "LineChecker",
    "ScriptedEvaluator",
    "ScriptedScorer",
    "StubParseChecker",
    "evaluation_result",
    "jd_result",
    "resume_result",
]

INVENTED = "INVENTED"
"""A line containing this marker fails the fake fabrication check."""


def resume_result(
    *lines: str,
    member_id: str = "asha",
    turns: int = 1,
    output_tokens: int = 500,
) -> StepResult:
    """A scripted tailor step result."""
    texts = lines or ("Built a FastAPI service handling 2,000 requests per second",)
    resume = TailoredResume(
        member_id=member_id,
        fact_bank_version=1,
        iteration=1,
        sections=[
            ResumeSection(
                name="Experience",
                lines=[TailoredLine(text=t, fact_ids=["bullet-1"]) for t in texts],
            )
        ],
    )
    return StepResult.ok(resume, usage=Usage(turns=turns, output_tokens=output_tokens))


def evaluation_result(score: float, summary: str = "solid", *, turns: int = 1) -> StepResult:
    """A scripted evaluator step result."""
    report = EvaluationReport(score=score, summary=summary, concerns=["thin on metrics"])
    return StepResult.ok(report, usage=Usage(turns=turns, output_tokens=200))


def jd_result(**fields: object) -> StepResult:
    """A scripted JD extraction step result."""
    data: dict[str, object] = {
        "title": "Backend Engineer II",
        "company": "Acme Careers Testbed",
        "required_skills": ["Python", "FastAPI"],
        "keywords": ["Python", "FastAPI", "PostgreSQL"],
    }
    data.update(fields)
    return StepResult.ok(JdExtraction.model_validate(data), usage=Usage(turns=1))


class DriverJdExtractor:
    """A :class:`JdExtractor` that runs one tool-less step."""

    async def extract(
        self, member_id: str, posting: JobPosting, driver: BrainDriver
    ) -> JdExtraction:
        spec = StepSpec(
            kind=StepKind.JD_EXTRACT,
            name="jd_extract.v1",
            member_id=member_id,
            instructions="Extract the JD fields.",
            input={"jd": posting.description},
            untrusted_keys=["jd"],
            output_schema=StepSpec.schema_for(JdExtraction),
        )
        return (await driver.run(spec)).parse(JdExtraction)


class DriverTailorer:
    """A :class:`Tailorer` that runs one step and records every request."""

    def __init__(self) -> None:
        self.requests: list[TailorRequest] = []

    async def tailor(self, request: TailorRequest, driver: BrainDriver) -> TailoredResume:
        self.requests.append(request)
        spec = StepSpec(
            kind=StepKind.TAILOR,
            name="tailor.v1",
            member_id=request.member_id,
            opportunity_id=request.opportunity_id,
            instructions="Tailor from the fact bank only.",
            input={"iteration": request.iteration, "targets": list(request.target_keywords)},
        )
        return (await driver.run(spec)).parse(TailoredResume)


class ScriptedEvaluator:
    """An :class:`Evaluator` that runs its own step (never the tailor's)."""

    def __init__(self) -> None:
        self.graded: list[TailoredResume] = []

    async def evaluate(
        self, resume: TailoredResume, jd: JdExtraction, driver: BrainDriver
    ) -> EvaluationReport:
        self.graded.append(resume)
        spec = StepSpec(
            kind=StepKind.EVALUATE,
            name="evaluate.v1",
            member_id=resume.member_id,
            opportunity_id=resume.opportunity_id,
            instructions="Grade the resume against the rubric.",
            input={"resume": resume.plain_text()},
        )
        return (await driver.run(spec)).parse(EvaluationReport)


class LineChecker:
    """A :class:`FabricationChecker`: any line with :data:`INVENTED` fails."""

    def check(self, resume: TailoredResume, fact_bank: FactBank) -> FabricationCheck:
        violations = [
            FabricationViolation(kind=FabricationViolationKind.NEW_SKILL, line=line.text)
            for line in resume.lines()
            if INVENTED in line.text
        ]
        return FabricationCheck(passed=not violations, violations=violations)


class ScriptedScorer:
    """A :class:`Scorer` returning one scripted report per call."""

    def __init__(self, reports: Iterable[ScoreReport]) -> None:
        self._reports = deque(reports)
        self.calls = 0

    def queue(self, *reports: ScoreReport) -> None:
        self._reports.extend(reports)

    def score(self, resume_text: str, jd: JdExtraction, master: FactBank) -> ScoreReport:
        self.calls += 1
        return self._reports.popleft()

    @staticmethod
    def report(
        total: float, *, missing_in_master: list[str] | None = None, gaps: list[str] | None = None
    ) -> ScoreReport:
        return ScoreReport(
            total=total,
            missing_keywords=[*(missing_in_master or []), *(gaps or [])],
            missing_in_master=missing_in_master or [],
            genuine_gaps=gaps or [],
        )


class FileRenderer:
    """A :class:`Renderer` that writes the plain text to a file and hashes it."""

    def __init__(self) -> None:
        self.rendered: list[TailoredResume] = []
        self.calls: list[tuple[OutputFormat, str | None]] = []
        """``(fmt, template)`` of every render call (C11)."""

    def render(
        self,
        resume: TailoredResume,
        contact: ContactInfo,
        *,
        fmt: OutputFormat,
        out_dir: Path,
        template: str | None = None,
    ) -> ResumeArtifact:
        self.rendered.append(resume)
        self.calls.append((fmt, template))
        body = f"{contact.full_name}\n{contact.email}\n{resume.plain_text()}\n".encode()
        path = out_dir / f"resume-{resume.iteration}.{fmt.value}"
        path.write_bytes(body)
        return ResumeArtifact(
            path=str(path),
            sha256=hashlib.sha256(body).hexdigest(),
            format=fmt,
            template=Path(template).name if template else "builtin-ats",
            page_count=1,
        )


class StubParseChecker:
    """A :class:`ParseChecker` with a fixed verdict."""

    def __init__(self, *, passed: bool = True) -> None:
        self._passed = passed

    def check(
        self,
        path: Path,
        *,
        expected_contact: ContactInfo | None = None,
        expected_headings: Sequence[str] | None = None,
    ) -> ParseCheck:
        del expected_headings
        return ParseCheck(
            extractable=self._passed,
            reading_order_ok=True,
            contact_found=True,
            issues=[] if self._passed else ["no text layer"],
        )
