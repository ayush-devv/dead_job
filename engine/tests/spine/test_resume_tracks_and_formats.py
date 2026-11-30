"""Resume tracks (ON5, C2) and output formats and templates (C11) in the job workflow.

The member's tracks, output format and template come from the ``resume`` config section.
The workflow picks the best track for each JD before tailoring, and renders the chosen
version as PDF, or as DOCX when the member or the portal asks for it, with the member's
own template when it renders that format. No real model: scripted :class:`FakeDriver`.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from pydantic import ValidationError

from snoozehire.adapters.base import BaseFormAdapter
from snoozehire.contracts.config import ResumeConfig, SnoozeHireConfig
from snoozehire.contracts.driver import StepKind
from snoozehire.contracts.jobs import JobPosting, ParkReason
from snoozehire.contracts.resume import (
    ContactInfo,
    FactBank,
    OutputFormat,
    Profile,
    ResumeArtifact,
    ResumeTrack,
    TailoredResume,
)
from snoozehire.mcp import ActiveRuns, JobTokenService
from snoozehire.mcp.access import EngineToolAccess
from snoozehire.render.layout import RenderError
from snoozehire.spine.apply import AdapterApplyExecutor, AgentApplyExecutor
from snoozehire.spine.workflow import JobRunStatus, JobWorkflow, choose_output
from tests.contracts.fakes import InMemoryPolicy, StaticAnswerProvider
from tests.spine.browser_fakes import FakeAdapter, FakeSessions
from tests.spine.harness import Harness, ScriptedExecutor
from tests.spine.resume_fakes import (
    FileRenderer,
    ScriptedScorer,
    evaluation_result,
    jd_result,
    resume_result,
)

BACKEND = ResumeTrack(
    id="backend",
    name="Backend",
    include_keywords=["Python", "FastAPI", "PostgreSQL", "backend"],
    exclude_keywords=["PyTorch"],
    fact_ids=["bullet-1"],
)
AI = ResumeTrack(
    id="ai",
    name="AI",
    include_keywords=["PyTorch", "LLM", "machine learning"],
    default=True,
)


def _harness(
    tmp_path: Path,
    config: SnoozeHireConfig,
    fact_bank: FactBank,
    profile: Profile,
    **resume: object,
) -> Harness:
    section = ResumeConfig.model_validate(resume)
    return Harness(tmp_path, config.model_copy(update={"resume": section}), fact_bank, profile)


def _script(h: Harness, **jd: object) -> None:
    h.driver.queue(jd_result(**jd), kind=StepKind.JD_EXTRACT)
    h.driver.queue(resume_result(), kind=StepKind.TAILOR)
    h.driver.queue(evaluation_result(95.0), kind=StepKind.EVALUATE)
    h.scorer.queue(ScriptedScorer.report(95.0))


# --------------------------------------------------------------------------- ON5, C2 tracks


async def test_backend_jd_is_tailored_with_the_backend_track(
    tmp_path: Path,
    asha_config: SnoozeHireConfig,
    asha_fact_bank: FactBank,
    asha_profile: Profile,
    sample_posting: JobPosting,
) -> None:
    h = _harness(tmp_path, asha_config, asha_fact_bank, asha_profile, tracks=[AI, BACKEND])
    opp = await h.eligible(sample_posting)
    _script(h)  # "Backend Engineer II": Python, FastAPI, PostgreSQL

    report = await JobWorkflow(h.services()).run("asha", opp.id)

    assert report.status is JobRunStatus.SUBMITTED, report.detail
    (request,) = h.tailorer.requests
    assert request.track == BACKEND  # not the default AI track
    assert report.track_id == "backend"
    provenance = await h.provenance.get("asha", opp.id)
    assert provenance is not None
    assert provenance.track_id == "backend"  # C10: which track went to which company


async def test_ai_jd_is_tailored_with_the_ai_track(
    tmp_path: Path,
    asha_config: SnoozeHireConfig,
    asha_fact_bank: FactBank,
    asha_profile: Profile,
    sample_posting: JobPosting,
) -> None:
    h = _harness(tmp_path, asha_config, asha_fact_bank, asha_profile, tracks=[BACKEND, AI])
    opp = await h.eligible(sample_posting)
    _script(
        h,
        title="Machine Learning Engineer",
        required_skills=["PyTorch", "Python"],
        keywords=["LLM", "PyTorch"],
    )

    report = await JobWorkflow(h.services()).run("asha", opp.id)

    assert report.status is JobRunStatus.SUBMITTED, report.detail
    assert h.tailorer.requests[0].track == AI  # BACKEND excludes PyTorch
    assert report.track_id == "ai"


async def test_without_tracks_the_whole_fact_bank_is_used(
    tmp_path: Path,
    asha_config: SnoozeHireConfig,
    asha_fact_bank: FactBank,
    asha_profile: Profile,
    sample_posting: JobPosting,
) -> None:
    h = _harness(tmp_path, asha_config, asha_fact_bank, asha_profile)
    opp = await h.eligible(sample_posting)
    _script(h)

    report = await JobWorkflow(h.services()).run("asha", opp.id)

    assert report.status is JobRunStatus.SUBMITTED, report.detail
    assert h.tailorer.requests[0].track is None
    assert report.track_id is None


# --------------------------------------------------------------------------- C11 formats


async def test_default_is_a_pdf_from_the_builtin_template(
    tmp_path: Path,
    asha_config: SnoozeHireConfig,
    asha_fact_bank: FactBank,
    asha_profile: Profile,
    sample_posting: JobPosting,
) -> None:
    h = _harness(tmp_path, asha_config, asha_fact_bank, asha_profile)
    opp = await h.eligible(sample_posting)
    _script(h)

    await JobWorkflow(h.services()).run("asha", opp.id)

    assert h.renderer.calls == [(OutputFormat.PDF, None)]
    assert h.executor.jobs[0].resume.format is OutputFormat.PDF


async def test_configured_docx_is_rendered_and_uploaded(
    tmp_path: Path,
    asha_config: SnoozeHireConfig,
    asha_fact_bank: FactBank,
    asha_profile: Profile,
    sample_posting: JobPosting,
) -> None:
    h = _harness(tmp_path, asha_config, asha_fact_bank, asha_profile, output_format="docx")
    opp = await h.eligible(sample_posting)
    _script(h)

    report = await JobWorkflow(h.services()).run("asha", opp.id)

    assert report.status is JobRunStatus.SUBMITTED, report.detail
    assert h.renderer.calls == [(OutputFormat.DOCX, None)]
    assert h.executor.jobs[0].resume.format is OutputFormat.DOCX
    assert h.executor.jobs[0].resume.path.endswith(".docx")


async def test_a_docx_only_portal_gets_docx(
    tmp_path: Path,
    asha_config: SnoozeHireConfig,
    asha_fact_bank: FactBank,
    asha_profile: Profile,
    sample_posting: JobPosting,
) -> None:
    h = _harness(tmp_path, asha_config, asha_fact_bank, asha_profile)  # PDF configured
    h.executor = ScriptedExecutor(formats=(OutputFormat.DOCX,))
    opp = await h.eligible(sample_posting)
    _script(h)

    report = await JobWorkflow(h.services()).run("asha", opp.id)

    assert report.status is JobRunStatus.SUBMITTED, report.detail
    assert h.renderer.calls == [(OutputFormat.DOCX, None)]
    assert h.executor.jobs[0].resume.format is OutputFormat.DOCX


async def test_the_members_latex_template_is_used(
    tmp_path: Path,
    asha_config: SnoozeHireConfig,
    asha_fact_bank: FactBank,
    asha_profile: Profile,
    sample_posting: JobPosting,
) -> None:
    h = _harness(tmp_path, asha_config, asha_fact_bank, asha_profile, template="asha.tex")
    opp = await h.eligible(sample_posting)
    _script(h)

    report = await JobWorkflow(h.services()).run("asha", opp.id)

    assert report.status is JobRunStatus.SUBMITTED, report.detail
    expected = (tmp_path / "data" / "asha" / "templates" / "asha.tex").resolve()
    assert h.renderer.calls == [(OutputFormat.PDF, str(expected))]
    provenance = await h.provenance.get("asha", opp.id)
    assert provenance is not None
    assert provenance.artifact.template == "asha.tex"


async def test_the_members_docx_template_is_used(
    tmp_path: Path,
    asha_config: SnoozeHireConfig,
    asha_fact_bank: FactBank,
    asha_profile: Profile,
    sample_posting: JobPosting,
) -> None:
    h = _harness(
        tmp_path,
        asha_config,
        asha_fact_bank,
        asha_profile,
        output_format="docx",
        template="mine.docx",
    )
    opp = await h.eligible(sample_posting)
    _script(h)

    await JobWorkflow(h.services()).run("asha", opp.id)

    expected = (tmp_path / "data" / "asha" / "templates" / "mine.docx").resolve()
    assert h.renderer.calls == [(OutputFormat.DOCX, str(expected))]


async def test_docx_portal_with_a_latex_template_falls_back_to_builtin_docx(
    tmp_path: Path,
    asha_config: SnoozeHireConfig,
    asha_fact_bank: FactBank,
    asha_profile: Profile,
    sample_posting: JobPosting,
) -> None:
    # A .tex template can only make a PDF; the DOCX-only portal still gets a DOCX.
    h = _harness(tmp_path, asha_config, asha_fact_bank, asha_profile, template="asha.tex")
    h.executor = ScriptedExecutor(formats=(OutputFormat.DOCX,))
    opp = await h.eligible(sample_posting)
    _script(h)

    report = await JobWorkflow(h.services()).run("asha", opp.id)

    assert report.status is JobRunStatus.SUBMITTED, report.detail
    assert h.renderer.calls == [(OutputFormat.DOCX, None)]


async def test_a_template_linking_outside_the_templates_folder_parks(
    tmp_path: Path,
    asha_config: SnoozeHireConfig,
    asha_fact_bank: FactBank,
    asha_profile: Profile,
    sample_posting: JobPosting,
) -> None:
    # TM2: a template is read only from the member's own templates folder.
    elsewhere = tmp_path / "data" / "ravi" / "templates" / "ravi.tex"
    elsewhere.parent.mkdir(parents=True)
    elsewhere.write_text("\\documentclass{article}", encoding="utf-8")
    link = tmp_path / "data" / "asha" / "templates" / "asha.tex"
    link.parent.mkdir(parents=True)
    link.symlink_to(elsewhere)
    h = _harness(tmp_path, asha_config, asha_fact_bank, asha_profile, template="asha.tex")
    opp = await h.eligible(sample_posting)
    _script(h)

    report = await JobWorkflow(h.services()).run("asha", opp.id)

    assert report.status is JobRunStatus.PARKED
    assert report.park_reason is ParkReason.OTHER
    assert "outside your templates folder" in report.detail
    assert h.renderer.calls == []
    assert h.executor.jobs == []


class _BrokenRenderer(FileRenderer):
    def render(
        self,
        resume: TailoredResume,
        contact: ContactInfo,
        *,
        fmt: OutputFormat,
        out_dir: Path,
        template: str | None = None,
    ) -> ResumeArtifact:
        self.calls.append((fmt, template))
        msg = "DOCX template not found or not a .docx file: mine.docx"
        raise RenderError(msg)


async def test_a_render_failure_parks_the_job(
    tmp_path: Path,
    asha_config: SnoozeHireConfig,
    asha_fact_bank: FactBank,
    asha_profile: Profile,
    sample_posting: JobPosting,
) -> None:
    h = _harness(
        tmp_path,
        asha_config,
        asha_fact_bank,
        asha_profile,
        output_format="docx",
        template="mine.docx",
    )
    h.renderer = _BrokenRenderer()
    opp = await h.eligible(sample_posting)
    _script(h)

    report = await JobWorkflow(h.services()).run("asha", opp.id)

    assert report.status is JobRunStatus.PARKED
    assert "could not be rendered" in report.detail
    assert h.executor.jobs == []


# --------------------------------------------------------------------------- choose_output


@pytest.mark.parametrize(
    ("resume", "accepted", "expected"),
    [
        ({}, None, (OutputFormat.PDF, None)),
        ({}, (OutputFormat.PDF, OutputFormat.DOCX), (OutputFormat.PDF, None)),
        ({}, (OutputFormat.DOCX,), (OutputFormat.DOCX, None)),
        ({"output_format": "docx"}, (OutputFormat.PDF,), (OutputFormat.PDF, None)),
        ({"template": "cv.tex"}, None, (OutputFormat.PDF, "cv.tex")),
        ({"template": "cv.tex"}, (OutputFormat.DOCX,), (OutputFormat.DOCX, None)),
        (
            {"output_format": "docx", "template": "cv.docx"},
            (OutputFormat.DOCX, OutputFormat.PDF),
            (OutputFormat.DOCX, "cv.docx"),
        ),
    ],
)
def test_choose_output(
    resume: dict[str, object],
    accepted: tuple[OutputFormat, ...] | None,
    expected: tuple[OutputFormat, str | None],
) -> None:
    assert choose_output(ResumeConfig.model_validate(resume), accepted) == expected


# --------------------------------------------------------------------------- adapters (C11)


class _DocxOnly(FakeAdapter):
    @property
    def resume_formats(self) -> tuple[OutputFormat, ...]:
        return (OutputFormat.DOCX,)


def test_executors_report_what_the_portals_upload_takes(sample_posting: JobPosting) -> None:
    def executor(*adapters: FakeAdapter) -> AdapterApplyExecutor:
        return AdapterApplyExecutor(
            adapters, FakeSessions(), lambda member: StaticAnswerProvider({}), InMemoryPolicy()
        )

    assert executor(_DocxOnly()).resume_formats(sample_posting) == (OutputFormat.DOCX,)
    assert executor(FakeAdapter()).resume_formats(sample_posting) is None  # undeclared
    assert executor().resume_formats(sample_posting) is None  # no adapter, no fallback
    assert BaseFormAdapter().resume_formats == (OutputFormat.PDF, OutputFormat.DOCX)


def test_tier2_has_no_format_restriction(sample_posting: JobPosting) -> None:
    access = EngineToolAccess(JobTokenService(), ActiveRuns(), "http://127.0.0.1:1/mcp")
    agent = AgentApplyExecutor(access, FakeSessions())
    assert agent.resume_formats(sample_posting) is None
    fallback = AdapterApplyExecutor(
        [],
        FakeSessions(),
        lambda member: StaticAnswerProvider({}),
        InMemoryPolicy(),
        fallback=agent,
    )
    assert fallback.resume_formats(sample_posting) is None


# --------------------------------------------------------------------------- config (G2)


@pytest.mark.parametrize(
    ("section", "problem"),
    [
        ({"tracks": [BACKEND.model_dump(), BACKEND.model_dump()]}, "unique"),
        ({"tracks": [AI.model_dump(), {**BACKEND.model_dump(), "default": True}]}, "default"),
        ({"template": "../ravi/templates/cv.tex"}, "templates folder"),
        ({"template": "/etc/cv.tex"}, "templates folder"),
        ({"template": "C:/cv.tex"}, "templates folder"),
        ({"template": "cv.pdf"}, ".docx or a .tex"),
        ({"template": "cv.docx"}, "output_format"),
        ({"template": "cv.tex", "output_format": "docx"}, "output_format"),
    ],
)
def test_resume_config_is_validated(section: dict[str, object], problem: str) -> None:
    with pytest.raises(ValidationError, match=problem):
        ResumeConfig.model_validate(section)


def test_resume_config_round_trips_in_the_member_config(asha_config: SnoozeHireConfig) -> None:
    data = asha_config.model_dump(mode="json")
    data["resume"] = {"tracks": [BACKEND.model_dump()], "output_format": "docx"}
    config = SnoozeHireConfig.model_validate(data)
    assert config.resume.tracks == [BACKEND]
    assert config.resume.output_format is OutputFormat.DOCX
    assert SnoozeHireConfig().resume == ResumeConfig()
