"""ATS loop control: tailor -> code score -> separate evaluator, at most N rounds
(C3-C8, C10, BF18, ADR-0003 "quality loop").

The loop is run by the spine in code, not by an agent, because "max 3" and "90" are
hard rules (ADR-0003). One round is:

1. a **tailor** step (fresh model run, fact bank only, C3);
2. the machine **fabrication check** (C3, BF8): a round that fails it can never be
   submitted, and its evaluator run is skipped to save budget;
3. the deterministic **ATS score** in code (C4, BF18);
4. the recruiter-rubric **evaluator**: a separate model run, never the tailor (C4).

The combined score is ``(1 - w) * ats + w * evaluation`` with ``w`` from
:class:`AtsLoopConfig` (ATS only when there is no evaluation). The loop stops when:

* the combined score reaches the target (C5, default 90): ``target_reached``;
* the round limit is reached (C5, default 3): ``max_iterations``;
* only genuine gaps remain, i.e. no missing keyword is in the fact bank but required
  skills are absent from it, so another round cannot help (C7): ``genuine_gaps_only``;
* the T7 budget is exhausted: ``budget_exceeded``;
* a model step fails: ``error``.

Retry rounds target only the missing keywords the fact bank already has (BF18) plus
the evaluator's and fabrication check's feedback. The best version is the highest
combined score among rounds that passed the fabrication check, submitted whatever its
score (C6: no floor). Only the chosen version is rendered and parse-checked (C8, C11).
Everything is recorded as :class:`Provenance` (C10).
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from pathlib import Path
from typing import cast

from pydantic import BaseModel, ConfigDict

from snoozehire.contracts._base import MemberId, OpportunityId
from snoozehire.contracts.config import AtsLoopConfig
from snoozehire.contracts.driver import Usage
from snoozehire.contracts.errors import KillSwitchEngaged, ModulePaused, Parked, SnoozeHireError
from snoozehire.contracts.jobs import ParkReason
from snoozehire.contracts.resume import (
    ContactInfo,
    EvaluationReport,
    Evaluator,
    FabricationCheck,
    FabricationChecker,
    FactBank,
    IterationRecord,
    JdExtraction,
    LoopStopReason,
    OutputFormat,
    ParseChecker,
    Provenance,
    Renderer,
    ResumeArtifact,
    ResumeTrack,
    Scorer,
    TailoredResume,
    Tailorer,
    TailorRequest,
)
from snoozehire.driver.claude_code import TOKEN_INVALID
from snoozehire.driver.metered import MeteredDriver

from .steps import InlineStepRunner, JsonDict, RetryLater, StepRunner, run_guarded

__all__ = [
    "AtsLoop",
    "AtsLoopFailed",
    "AtsLoopInput",
    "AtsLoopParts",
    "AtsLoopResult",
    "combined_score",
    "jd_sha256",
]


def jd_sha256(text: str) -> str:
    """The hash of a JD snapshot, as stored in provenance (C10)."""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def combined_score(ats: float, evaluation: EvaluationReport | None, weight: float) -> float:
    """``(1 - w) * ats + w * evaluation`` (ATS alone without an evaluation), 0-100."""
    if evaluation is None:
        return round(ats, 4)
    return round((1.0 - weight) * ats + weight * evaluation.score, 4)


@dataclass(frozen=True, slots=True)
class AtsLoopParts:
    """The resume-module implementations the loop calls."""

    tailorer: Tailorer
    checker: FabricationChecker
    scorer: Scorer
    renderer: Renderer
    evaluator: Evaluator | None = None
    parse_checker: ParseChecker | None = None


class AtsLoopInput(BaseModel):
    """Everything one loop run needs."""

    model_config = ConfigDict(extra="forbid", arbitrary_types_allowed=True)

    member_id: MemberId
    opportunity_id: OpportunityId
    fact_bank: FactBank
    jd: JdExtraction
    jd_text: str
    contact: ContactInfo
    out_dir: Path
    track: ResumeTrack | None = None
    """The member's track chosen for this JD (ON5, C2); None tailors from the whole bank."""
    output_format: OutputFormat = OutputFormat.PDF
    """PDF by default; DOCX when the member asks for it or the portal takes only DOCX
    (C11)."""
    template: str | None = None
    """The path of the member's own ``.docx`` or ``.tex`` template, or None for the
    built-in ATS template (C11). It must render ``output_format``."""


class AtsLoopResult(BaseModel):
    """The loop's outcome: provenance (C10) and the chosen round."""

    model_config = ConfigDict(extra="forbid")

    provenance: Provenance

    @property
    def chosen(self) -> IterationRecord:
        """The submitted round."""
        prov = self.provenance
        return next(it for it in prov.iterations if it.iteration == prov.chosen_iteration)

    @property
    def artifact(self) -> ResumeArtifact:
        """The rendered file to submit."""
        return self.provenance.artifact


class AtsLoopFailed(Parked):
    """No round produced a submittable resume; the job is parked with ``reason``."""

    code = "ats_loop_failed"

    def __init__(
        self,
        stop_reason: LoopStopReason,
        detail: str,
        iterations: list[IterationRecord],
        *,
        park_reason: ParkReason = ParkReason.OTHER,
    ) -> None:
        super().__init__(
            park_reason, detail, action="review the fact bank and the job", step="prepare"
        )
        self.stop_reason = stop_reason
        self.iterations = iterations


def _feedback(record: IterationRecord) -> str:
    parts: list[str] = []
    if record.evaluation is not None:
        if record.evaluation.summary:
            parts.append(f"Evaluator: {record.evaluation.summary}")
        parts.extend(f"Concern: {c}" for c in record.evaluation.concerns)
    parts.extend(
        f"Fabrication ({v.kind.value}): {v.line} {v.detail}".strip()
        for v in record.fabrication.violations
    )
    if record.ats.missing_in_master:
        joined = ", ".join(record.ats.missing_in_master)
        parts.append(f"Missing keywords that the fact bank supports: {joined}")
    return "\n".join(parts)


def _token_rejected(metered: MeteredDriver) -> bool:
    last = metered.steps[-1] if metered.steps else None
    return last is not None and (last.error or "").startswith(TOKEN_INVALID)


def _usage_since(metered: MeteredDriver, start: int) -> Usage:
    total = Usage()
    for step in metered.steps[start:]:
        total = total + step.usage
    return total


class AtsLoop:
    """Runs the tailor/score/evaluate loop for one opportunity (C5-C7)."""

    def __init__(self, parts: AtsLoopParts, config: AtsLoopConfig) -> None:
        self._parts = parts
        self._config = config

    async def run(
        self,
        request: AtsLoopInput,
        driver: MeteredDriver,
        *,
        steps: StepRunner | None = None,
    ) -> AtsLoopResult:
        """Run the loop. Raises :class:`AtsLoopFailed` when no round is submittable,
        or :class:`Parked` when the chosen file fails the parse check (C8)."""
        runner = steps or InlineStepRunner()
        records: list[IterationRecord] = []
        stop: LoopStopReason = LoopStopReason.MAX_ITERATIONS
        for iteration in range(1, self._config.max_iterations + 1):
            if driver.exhausted:
                stop = LoopStopReason.BUDGET_EXCEEDED
                break
            previous = records[-1] if records else None
            data = await run_guarded(
                runner,
                f"ats_round_{iteration}",
                lambda it=iteration, prev=previous: self._round_json(request, driver, it, prev),
            )
            if "error" in data:
                stop = (
                    LoopStopReason.BUDGET_EXCEEDED
                    if data.get("budget") is True
                    else LoopStopReason.ERROR
                )
                break
            record = IterationRecord.model_validate(data)
            records.append(record)
            reason = self._stop_reason(record, iteration)
            if reason is not None:
                stop = reason
                break
        return await self._finish(request, records, stop, runner)

    async def _round_json(
        self,
        request: AtsLoopInput,
        driver: MeteredDriver,
        iteration: int,
        previous: IterationRecord | None,
    ) -> JsonDict:
        try:
            record = await self._round(request, driver, iteration, previous)
        except (KillSwitchEngaged, ModulePaused):
            raise
        except SnoozeHireError as exc:
            if _token_rejected(driver):
                raise Parked(
                    ParkReason.TOKEN_INVALID,
                    "the Claude token was rejected",
                    action="paste a new token",
                    step="prepare",
                ) from exc
            return {"error": exc.message, "budget": driver.exhausted}
        return cast("JsonDict", record.model_dump(mode="json"))

    async def _round(
        self,
        request: AtsLoopInput,
        driver: MeteredDriver,
        iteration: int,
        previous: IterationRecord | None,
    ) -> IterationRecord:
        start = len(driver.steps)
        tailor_request = TailorRequest(
            member_id=request.member_id,
            opportunity_id=request.opportunity_id,
            fact_bank=request.fact_bank,
            jd=request.jd,
            track=request.track,
            iteration=iteration,
            previous=previous.resume if previous else None,
            target_keywords=list(previous.ats.missing_in_master) if previous else [],
            feedback=_feedback(previous) if previous else "",
        )
        resume: TailoredResume = await self._parts.tailorer.tailor(tailor_request, driver)
        resume = resume.model_copy(
            update={"iteration": iteration, "opportunity_id": request.opportunity_id}
        )
        fabrication: FabricationCheck = self._parts.checker.check(resume, request.fact_bank)
        ats = self._parts.scorer.score(resume.plain_text(), request.jd, request.fact_bank)
        evaluation: EvaluationReport | None = None
        evaluator = self._parts.evaluator
        if fabrication.passed and evaluator is not None and not driver.exhausted:
            try:
                evaluation = await evaluator.evaluate(resume, request.jd, driver)
            except (KillSwitchEngaged, ModulePaused):
                raise
            except SnoozeHireError:
                evaluation = None  # scored on ATS alone; a grader failure is not fit = 0 (BF9)
        return IterationRecord(
            iteration=iteration,
            resume=resume,
            ats=ats,
            evaluation=evaluation,
            fabrication=fabrication,
            combined_score=combined_score(ats.total, evaluation, self._config.evaluator_weight),
            usage=_usage_since(driver, start),
        )

    def _stop_reason(self, record: IterationRecord, iteration: int) -> LoopStopReason | None:
        passed = record.fabrication.passed
        if passed and record.combined_score >= self._config.target_score:
            return LoopStopReason.TARGET_REACHED
        if iteration >= self._config.max_iterations:
            return LoopStopReason.MAX_ITERATIONS
        if (
            passed
            and self._config.early_stop_on_genuine_gaps
            and not record.ats.missing_in_master
            and record.ats.genuine_gaps
        ):
            return LoopStopReason.GENUINE_GAPS_ONLY
        return None

    async def _finish(
        self,
        request: AtsLoopInput,
        records: list[IterationRecord],
        stop: LoopStopReason,
        runner: StepRunner,
    ) -> AtsLoopResult:
        passing = [r for r in records if r.fabrication.passed]
        if not passing:
            if stop is LoopStopReason.BUDGET_EXCEEDED:
                raise AtsLoopFailed(
                    stop,
                    "the model budget ran out before a truthful resume was ready (T7)",
                    records,
                    park_reason=ParkReason.BUDGET_EXCEEDED,
                )
            if stop is LoopStopReason.ERROR:
                # Transient (BF9): leave the job eligible; the T7 budget bounds retries.
                raise RetryLater("tailoring failed before any usable round")
            raise AtsLoopFailed(
                LoopStopReason.FABRICATION_FAILED,
                "no tailored version passed the fabrication check (C3)",
                records,
            )
        best = max(passing, key=lambda r: (r.combined_score, -r.iteration))
        data = await run_guarded(runner, "ats_render", lambda: self._render_json(request, best))
        artifact = ResumeArtifact.model_validate(data)
        check = artifact.parse_check
        if check is not None and not check.passed:
            detail = "; ".join(check.issues) or "not ATS-parseable"
            raise Parked(
                ParkReason.OTHER,
                f"the rendered resume failed the parse check (C8): {detail}",
                action="check the resume template",
                step="prepare",
            )
        iterations = [
            r.model_copy(update={"artifact": artifact}) if r.iteration == best.iteration else r
            for r in records
        ]
        keywords = list(dict.fromkeys([*request.jd.keywords, *request.jd.required_skills]))
        provenance = Provenance(
            member_id=request.member_id,
            opportunity_id=request.opportunity_id,
            fact_bank_version=request.fact_bank.version,
            track_id=request.track.id if request.track else None,
            jd_sha256=jd_sha256(request.jd_text),
            keywords=keywords,
            iterations=iterations,
            chosen_iteration=best.iteration,
            stop_reason=stop,
            artifact=artifact,
        )
        return AtsLoopResult(provenance=provenance)

    async def _render_json(self, request: AtsLoopInput, best: IterationRecord) -> JsonDict:
        request.out_dir.mkdir(parents=True, exist_ok=True)
        try:
            artifact = self._parts.renderer.render(
                best.resume,
                request.contact,
                fmt=request.output_format,
                out_dir=request.out_dir,
                template=request.template,
            )
        except Parked:
            raise
        except SnoozeHireError as exc:
            # A missing or broken template, or no TeX toolchain: the member must act.
            raise Parked(
                ParkReason.OTHER,
                f"the resume could not be rendered (C11): {exc.message}"[:2000],
                action="fix or remove your resume template (resume.template), then resume",
                step="prepare",
            ) from exc
        checker = self._parts.parse_checker
        if checker is not None and artifact.parse_check is None:
            check = checker.check(Path(artifact.path), expected_contact=request.contact)
            artifact = artifact.model_copy(update={"parse_check": check})
        return cast("JsonDict", artifact.model_dump(mode="json"))
