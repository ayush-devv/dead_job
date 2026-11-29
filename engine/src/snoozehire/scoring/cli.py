"""``snoozehire ats score``: the deterministic ATS score of a resume file (C4, BF18).

The JD can be a JSON :class:`~snoozehire.contracts.resume.JdExtraction` or plain text
(first line = title; fields extracted with the offline heuristic). The master fact bank
(``--bank``, JSON) enables ``missing_in_master`` and ``genuine_gaps``; without it the
resume's own facts are imported and used.
"""

from __future__ import annotations

from pathlib import Path
from typing import Annotated

import typer

from snoozehire.contracts.jobs import ApplyRoute, ApplyRouteKind, JobPosting, SourceKind, SourceRef
from snoozehire.contracts.resume import FactBank, JdExtraction
from snoozehire.profile.importer import ResumeImporter
from snoozehire.render.parse_check import extract_text
from snoozehire.tailoring.jd import HeuristicJdExtractor

from .ats import DeterministicAtsScorer

__all__ = ["COMMAND_NAME", "app", "load_jd"]

COMMAND_NAME = "ats"

app = typer.Typer(help="Deterministic ATS scoring (no model).", no_args_is_help=True)


@app.callback()
def _group() -> None:
    """Deterministic ATS scoring (no model)."""


def load_jd(path: Path) -> JdExtraction:
    """A JD from JSON (extraction) or text (heuristic extraction)."""
    text = path.read_text("utf-8")
    if path.suffix.lower() == ".json":
        return JdExtraction.model_validate_json(text)
    lines = [ln for ln in text.splitlines() if ln.strip()]
    title = lines[0].strip()[:512] if lines else "Job"
    posting = JobPosting(
        title=title,
        company="-",
        description=text,
        apply_route=ApplyRoute(kind=ApplyRouteKind.UNKNOWN),
        source_refs=[SourceRef(source=SourceKind.MANUAL_URL)],
    )
    return HeuristicJdExtractor().extract_posting(posting)


@app.command("score")
def score_command(
    resume: Annotated[
        Path, typer.Argument(exists=True, dir_okay=False, help="PDF, DOCX, Markdown or text.")
    ],
    jd: Annotated[Path, typer.Argument(exists=True, dir_okay=False, help="JD as .json or text.")],
    bank: Annotated[
        Path | None, typer.Option(exists=True, dir_okay=False, help="Master fact bank JSON.")
    ] = None,
) -> None:
    """Score a resume file against a JD and list truthful retry targets (BF18)."""
    master = (
        FactBank.model_validate_json(bank.read_text("utf-8"))
        if bank is not None
        else ResumeImporter().import_file(resume, member_id="local").fact_bank
    )
    report = DeterministicAtsScorer().score(extract_text(resume), load_jd(jd), master)
    typer.echo(report.model_dump_json(indent=2))
    if not report.parse_ok:
        raise typer.Exit(code=2)
