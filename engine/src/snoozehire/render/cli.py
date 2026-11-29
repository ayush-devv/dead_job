"""``snoozehire render ...``: render the master resume and parse-check files (C8, C11, BF19).

* ``snoozehire render master bank.json --name "Asha Test" --email ...`` writes the
  untailored master resume (built-in template, or ``--template`` DOCX/LaTeX).
* ``snoozehire render check resume.pdf`` parses a file back like an ATS would.
"""

from __future__ import annotations

from pathlib import Path
from typing import Annotated

import typer

from snoozehire.contracts.resume import ContactInfo, FactBank, OutputFormat
from snoozehire.tailoring.tailor import FactBankTailorer, master_request

from .parse_check import ResumeParseChecker
from .renderer import ResumeRenderer

__all__ = ["COMMAND_NAME", "app"]

COMMAND_NAME = "render"

app = typer.Typer(help="Resume rendering and the ATS parse check.", no_args_is_help=True)


@app.command("check")
def check_command(
    path: Annotated[
        Path, typer.Argument(exists=True, dir_okay=False, help="A PDF or DOCX resume.")
    ],
) -> None:
    """Parse a file back and report what an ATS would see (C8, BF19)."""
    result = ResumeParseChecker().check(path)
    typer.echo(result.model_dump_json(indent=2))
    if not result.passed:
        raise typer.Exit(code=2)


@app.command("master")
def master_command(
    bank: Annotated[Path, typer.Argument(exists=True, dir_okay=False, help="Fact bank JSON.")],
    name: Annotated[str, typer.Option(help="Full name for the header.")],
    email: Annotated[str, typer.Option(help="Email for the header.")],
    out_dir: Annotated[Path, typer.Option(help="Where to write the file.")] = Path(),
    fmt: Annotated[OutputFormat, typer.Option("--format")] = OutputFormat.PDF,
    template: Annotated[
        str | None, typer.Option(help="builtin-ats, a .docx or a .tex file.")
    ] = None,
    phone: Annotated[str | None, typer.Option()] = None,
) -> None:
    """Render the untailored master resume from the fact bank (C11)."""
    facts = FactBank.model_validate_json(bank.read_text("utf-8"))
    contact = ContactInfo(full_name=name, email=email, phone=phone)
    resume = FactBankTailorer().build(master_request(facts))
    artifact = ResumeRenderer().render(resume, contact, fmt=fmt, out_dir=out_dir, template=template)
    typer.echo(artifact.model_dump_json(indent=2))
