"""``snoozehire profile ...``: resume import and the Q&A bank (ON1, ON2, ON11, BF10).

* ``snoozehire profile import resume.pdf`` reads the resume and shows the facts found
  for the member to confirm; ``--save`` stores them as a new fact-bank version.
* ``snoozehire profile qa list | stats | export | import`` manage the Q&A bank;
  importing over existing answers needs ``--overwrite`` (BF10).

Data lives under ``--data-dir`` (default: the per-OS user data directory).
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Annotated

import typer
from platformdirs import user_data_dir

from .importer import ImportResult, ResumeImporter
from .qa_bank import FileQaBankStore
from .store import FileFactBankProvider

__all__ = ["COMMAND_NAME", "app"]

COMMAND_NAME = "profile"

app = typer.Typer(help="Resume import, fact bank and Q&A bank.", no_args_is_help=True)
qa_app = typer.Typer(help="The Q&A bank of saved screening answers (BF10).", no_args_is_help=True)
app.add_typer(qa_app, name="qa")

DataDir = Annotated[
    Path | None,
    typer.Option("--data-dir", help="Member data root (default: the user data directory)."),
]
MemberOpt = Annotated[str, typer.Option("--member-id", "-m", help="Member ID.")]


def _root(data_dir: Path | None) -> Path:
    return data_dir or Path(user_data_dir("snoozehire", appauthor=False)) / "members"


def _summary(result: ImportResult) -> dict[str, object]:
    return {
        "contact": None if result.contact is None else result.contact.model_dump(mode="json"),
        "facts": [
            {
                "id": i.id,
                "kind": i.kind.value,
                "text": i.text,
                "parent": i.parent_id,
                "dates": [i.start, i.end] if i.start else None,
                "skills": i.skills,
                "source": i.source.locator,
            }
            for i in result.fact_bank.items
        ],
        "suggested_years": result.suggested_years,
        "unplaced": [f"{u.locator}: {u.text}" for u in result.unplaced],
        "warnings": result.warnings,
    }


@app.command("import")
def import_command(
    resume: Annotated[
        Path, typer.Argument(exists=True, dir_okay=False, help="PDF, DOCX, LaTeX or Markdown.")
    ],
    member_id: MemberOpt = "local",
    data_dir: DataDir = None,
    save: Annotated[bool, typer.Option(help="Store the facts as a new fact-bank version.")] = False,
) -> None:
    """Read a resume into facts with source references (ON2) and show them (ON1)."""
    result = ResumeImporter().import_file(resume, member_id=member_id)
    typer.echo(json.dumps(_summary(result), indent=2, ensure_ascii=False))
    if save:
        stored = asyncio.run(FileFactBankProvider(_root(data_dir)).save(result.fact_bank))
        typer.echo(
            f"saved fact bank version {stored.version} ({len(stored.items)} facts)", err=True
        )


@qa_app.command("list")
def qa_list(member_id: MemberOpt = "local", data_dir: DataDir = None) -> None:
    """List saved answers."""
    bank = FileQaBankStore(_root(data_dir)).load(member_id)
    for entry in bank.entries():
        country = f" [{entry.country}]" if entry.country else ""
        typer.echo(f"{entry.key}{country}: {json.dumps(entry.answer)} (used {entry.times_used}x)")


@qa_app.command("stats")
def qa_stats(member_id: MemberOpt = "local", data_dir: DataDir = None) -> None:
    """Totals, per-country counts and the most-used answers."""
    stats = FileQaBankStore(_root(data_dir)).load(member_id).stats()
    typer.echo(
        json.dumps(
            {
                "total": stats.total,
                "by_country": stats.by_country,
                "never_used": stats.never_used,
                "most_used": stats.most_used,
            },
            indent=2,
        )
    )


@qa_app.command("export")
def qa_export(
    member_id: MemberOpt = "local",
    data_dir: DataDir = None,
    fmt: Annotated[str, typer.Option("--format", help="json or csv")] = "json",
) -> None:
    """Print the Q&A bank as JSON or CSV."""
    bank = FileQaBankStore(_root(data_dir)).load(member_id)
    if fmt not in {"json", "csv"}:
        raise typer.BadParameter("format must be json or csv")
    typer.echo(bank.export_json() if fmt == "json" else bank.export_csv(), nl=False)


@qa_app.command("import")
def qa_import(
    source: Annotated[
        Path, typer.Argument(exists=True, dir_okay=False, help="A .json or .csv export.")
    ],
    member_id: MemberOpt = "local",
    data_dir: DataDir = None,
    overwrite: Annotated[bool, typer.Option(help="Replace answers that already exist.")] = False,
) -> None:
    """Import answers; existing ones are kept unless ``--overwrite`` (BF10)."""
    store = FileQaBankStore(_root(data_dir))
    bank = store.load(member_id)
    text = source.read_text("utf-8")
    report = (
        bank.import_csv(text, overwrite=overwrite)
        if source.suffix.lower() == ".csv"
        else bank.import_json(text, overwrite=overwrite)
    )
    store.save(bank)
    typer.echo(
        f"added {report.added}, overwritten {report.overwritten}, skipped {len(report.skipped)}"
    )
    if report.skipped and not overwrite:
        typer.echo("existing answers were kept; pass --overwrite to replace them", err=True)
