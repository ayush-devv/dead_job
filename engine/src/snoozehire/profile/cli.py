"""``snoozehire profile ...``: resume import, the profile and the Q&A bank (ON1-ON4,
ON9, ON11, BF10, BF13).

* ``snoozehire profile import resume.pdf`` reads the resume and shows the facts found
  for the member to confirm; ``--save`` stores them as a new fact-bank version. With
  ``--ai`` the AI also reads it (ON1: script + AI) on the member's metered driver, and
  only facts copied from the resume's own lines are offered; ``--ai --save`` stores
  the facts the last ``--ai`` run showed for the same file, without asking the AI again.
* ``snoozehire profile show`` prints the latest profile (or ``--version N``) and the
  years per skill as JSON.
* ``snoozehire profile edit`` changes contact details, work authorization per country
  (``--work-auth IN=citizen``), notice period, current and expected pay, relocation,
  preferred cities, standing answers (``--answer eeo_gender=...``) and years per skill
  (``--skill-years Python=5``), or takes a whole document from ``--file`` (what
  ``show`` prints). Each edit is saved as a new version; earlier ones are kept (ON11).
* ``snoozehire profile qa list | stats | export | import`` manage the Q&A bank;
  importing over existing answers needs ``--overwrite`` (BF10).

Data lives under ``--data-dir``, the members root (default: ``members`` in the
engine's data directory, ``$SNOOZEHIRE_DATA_DIR`` or the per-OS user data directory).
"""

from __future__ import annotations

import asyncio
import hashlib
import json
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, cast

import typer
import yaml
from pydantic import BaseModel, ConfigDict, ValidationError

from snoozehire.config.paths import default_data_dir
from snoozehire.contracts.config import RunMode
from snoozehire.contracts.errors import NotFound
from snoozehire.contracts.resume import FactBank, Profile

from .ai_import import AiProposal, add_ai_facts
from .editing import (
    AuthStatus,
    answer_key,
    authorization,
    changed_fields,
    edited_profile,
    fact_bank_changed,
    parse_pay,
    parse_work_auth,
    profile_changed,
    skill_years,
    with_answers,
    with_skill_years,
)
from .importer import ImportResult, ResumeImporter
from .qa_bank import FileQaBankStore
from .readers import SourceLine, read_lines
from .store import FileFactBankProvider, FileProfileStore

if TYPE_CHECKING:
    from snoozehire.app.engine import Engine

__all__ = ["COMMAND_NAME", "app"]


class _StoredProposal(BaseModel):
    """The AI proposal one ``import --ai`` run showed, kept until ``--save`` (ON1)."""

    model_config = ConfigDict(extra="forbid")

    sha256: str
    proposal: AiProposal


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
    """The members root: the engine reads profiles and fact banks from the same place."""
    return data_dir or default_data_dir() / "members"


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


def _open_engine(data_root: Path, mode: RunMode) -> Engine:
    """The engine ``console serve`` builds for ``data_root`` (the driver, the policy
    layer and the vault the AI reading needs); tests replace it."""
    from snoozehire.doctor.checks import open_engine

    return open_engine(data_root, mode)


async def _read_with_ai(
    data_root: Path, mode: RunMode, member_id: str, result: ImportResult, lines: list[SourceLine]
) -> AiProposal:
    """The AI pass on the member's metered driver (ON1, T7); never raises."""
    from snoozehire.app.resume_import import read_with_ai
    from snoozehire.store.migrations import current_revision, head_revision

    try:
        engine = _open_engine(data_root, mode)
    except Exception as exc:
        return AiProposal(note=f"The engine could not start ({type(exc).__name__}).")
    try:
        if await current_revision(engine.db) != head_revision():
            return AiProposal(
                note="The database is not set up yet: run 'snoozehire store migrate' first."
            )
        return await read_with_ai(engine, member_id, result, lines)
    except Exception as exc:
        return AiProposal(note=f"The AI reading did not finish ({type(exc).__name__}).")
    finally:
        await engine.close()


def _proposal_path(root: Path, member_id: str) -> Path:
    return root / member_id / "imports" / "ai-proposal.json"


def _shown_proposal(root: Path, member_id: str, digest: str) -> AiProposal | None:
    """The proposal shown for this very file by the last ``--ai`` run, if any."""
    path = _proposal_path(root, member_id)
    try:
        stored = _StoredProposal.model_validate_json(path.read_text("utf-8"))
    except (OSError, ValidationError):
        return None
    return stored.proposal if stored.sha256 == digest else None


def _ai_summary(proposal: AiProposal) -> dict[str, object]:
    return {
        "ran": proposal.ran,
        "note": proposal.note,
        "accepted": [
            {
                "id": i.id,
                "kind": i.kind.value,
                "text": i.text,
                "parent": i.parent_id,
                "skills": i.skills,
                "years": i.years,
                "source": i.source.locator,
            }
            for i in proposal.accepted
        ],
        "rejected": [
            {"kind": r.kind.value, "text": r.text, "lines": r.lines, "reason": r.reason}
            for r in proposal.rejected
        ],
    }


@app.command("import")
def import_command(
    resume: Annotated[
        Path, typer.Argument(exists=True, dir_okay=False, help="PDF, DOCX, LaTeX or Markdown.")
    ],
    member_id: MemberOpt = "local",
    data_dir: DataDir = None,
    save: Annotated[bool, typer.Option(help="Store the facts as a new fact-bank version.")] = False,
    ai: Annotated[
        bool,
        typer.Option(
            "--ai",
            help="Also let the AI read the resume for what the script missed (ON1). Only "
            "facts copied from your own lines are offered; needs the member's Claude Code "
            "token, and the usage counts against the model budget (T7).",
        ),
    ] = False,
    mode: Annotated[
        RunMode, typer.Option("--mode", help="laptop or server layout (for --ai).")
    ] = RunMode.LAPTOP,
    drop: Annotated[
        list[str] | None,
        typer.Option(
            "--drop", help="With --ai --save: an AI fact ID the member did not confirm; repeatable."
        ),
    ] = None,
) -> None:
    """Read a resume into facts with source references (ON2) and show them (ON1).

    With ``--ai`` the AI's facts are listed under ``ai`` (accepted, and rejected with
    the reason). ``--save`` then stores the script's facts plus the accepted AI facts
    exactly as shown by the last ``--ai`` run of the same file (the AI is not asked
    again), less any ``--drop`` ones."""
    root = _root(data_dir)
    fmt, lines = read_lines(resume)
    result = ResumeImporter().parse(lines, member_id=member_id, file_name=resume.name, fmt=fmt)
    summary = _summary(result)
    proposal: AiProposal | None = None
    if ai:
        digest = hashlib.sha256(resume.read_bytes()).hexdigest()
        proposal = _shown_proposal(root, member_id, digest) if save else None
        if proposal is None:
            proposal = asyncio.run(_read_with_ai(root.parent, mode, member_id, result, lines))
        if not save:
            path = _proposal_path(root, member_id)
            path.parent.mkdir(parents=True, exist_ok=True)
            stored = _StoredProposal(sha256=digest, proposal=proposal)
            path.write_text(stored.model_dump_json(indent=2), "utf-8")
        summary["ai"] = _ai_summary(proposal)
    typer.echo(json.dumps(summary, indent=2, ensure_ascii=False))
    if not save:
        if proposal is not None and proposal.accepted:
            typer.echo(
                "check the 'ai' facts above; '--ai --save' stores them as shown, with the "
                "script's facts",
                err=True,
            )
        return
    bank = result.fact_bank
    if proposal is not None:
        dropped = set(drop or [])
        kept = [f for f in proposal.accepted if f.id not in dropped]
        bank, added = add_ai_facts(bank, kept)
        typer.echo(f"added {len(added)} fact(s) the AI found", err=True)
    stored_bank = asyncio.run(FileFactBankProvider(root).save(bank))
    _proposal_path(root, member_id).unlink(missing_ok=True)
    typer.echo(
        f"saved fact bank version {stored_bank.version} ({len(stored_bank.items)} facts)",
        err=True,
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


# --------------------------------------------------------------------------- profile


def _fail(message: str) -> typer.Exit:
    typer.echo(f"error: {message}", err=True)
    return typer.Exit(code=2)


@app.command("show")
def show_command(
    member_id: MemberOpt = "local",
    data_dir: DataDir = None,
    version: Annotated[
        int | None, typer.Option(min=1, help="One saved version instead of the latest.")
    ] = None,
) -> None:
    """Print the profile and the years per skill as JSON (ON3, ON11)."""
    root = _root(data_dir)
    profiles = FileProfileStore(root)
    profile = asyncio.run(
        profiles.get(member_id, version) if version is not None else profiles.latest(member_id)
    )
    if profile is None:
        if version is not None:
            raise _fail(f"there is no profile version {version}")
        raise _fail("no profile saved yet; use 'snoozehire profile edit' or the console")
    bank = asyncio.run(FileFactBankProvider(root).latest(member_id))
    document = {"profile": profile.model_dump(mode="json"), "skill_years": skill_years(bank)}
    typer.echo(json.dumps(document, indent=2, ensure_ascii=False))


def _read_document(path: Path) -> tuple[dict[str, object], dict[str, float | None]]:
    """A ``show`` document (or a bare profile) -> (profile fields, skill years)."""
    raw: object = yaml.safe_load(path.read_text("utf-8")) or {}
    if not isinstance(raw, Mapping):
        msg = f"{path.name} is not a JSON or YAML object"
        raise ValueError(msg)
    document = cast("Mapping[str, object]", raw)
    body = document.get("profile", document)
    if not isinstance(body, Mapping):
        msg = f"{path.name}: 'profile' must be an object"
        raise ValueError(msg)
    years_raw = document.get("skill_years") if "profile" in document else None
    years: dict[str, float | None] = {}
    if isinstance(years_raw, Mapping):
        for name, value in cast("Mapping[object, object]", years_raw).items():
            if value is not None and not isinstance(value, int | float):
                msg = f"{path.name}: years for {name!s} must be a number or null"
                raise ValueError(msg)
            years[str(name)] = None if value is None else float(value)
    return {str(k): v for k, v in cast("Mapping[object, object]", body).items()}, years


def _key_values(items: Sequence[str], what: str) -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []
    for item in items:
        key, sep, value = item.partition("=")
        if not sep or not key.strip():
            msg = f"{what} {item!r}: use KEY=VALUE"
            raise ValueError(msg)
        out.append((key.strip(), value.strip()))
    return out


def _years(items: Sequence[str]) -> dict[str, float | None]:
    out: dict[str, float | None] = {}
    for name, value in _key_values(items, "--skill-years"):
        try:
            out[name] = float(value) if value else None
        except ValueError:
            msg = f"--skill-years {name}={value}: YEARS must be a number (empty clears it)"
            raise ValueError(msg) from None
    return out


def _authorizations(current: Profile | None, specs: Sequence[str]) -> list[dict[str, object]]:
    records = {w.country: w for w in current.work_authorization} if current else {}
    for spec in specs:
        country, status = parse_work_auth(spec)
        if status is None:
            records.pop(country, None)
        else:
            notes = records[country].notes if country in records else ""
            records[country] = authorization(country, status, notes=notes)
    return [w.model_dump() for w in records.values()]


@app.command("edit")
def edit_command(
    member_id: MemberOpt = "local",
    data_dir: DataDir = None,
    file: Annotated[
        Path | None,
        typer.Option(
            "--file",
            exists=True,
            dir_okay=False,
            help="A JSON or YAML document as 'profile show' prints it; its fields replace "
            "the current ones. Options below are applied after it.",
        ),
    ] = None,
    name: Annotated[str | None, typer.Option("--name", help="Full name.")] = None,
    email: Annotated[str | None, typer.Option("--email", help="Email address.")] = None,
    phone: Annotated[str | None, typer.Option("--phone", help="Phone number.")] = None,
    city: Annotated[str | None, typer.Option("--city", help="Current city.")] = None,
    country: Annotated[
        str | None, typer.Option("--country", help="Current country, two letters (IN).")
    ] = None,
    work_auth: Annotated[
        list[str] | None,
        typer.Option(
            "--work-auth",
            help="COUNTRY=STATUS, repeatable. STATUS: "
            + ", ".join(s.value for s in AuthStatus)
            + "; 'clear' removes the country.",
        ),
    ] = None,
    notice_days: Annotated[
        int | None, typer.Option("--notice-days", min=0, max=365, help="Notice period in days.")
    ] = None,
    current_pay: Annotated[
        str | None,
        typer.Option("--current-pay", help="'AMOUNT CURRENCY [INTERVAL]' or 'clear'."),
    ] = None,
    expected_pay: Annotated[
        str | None,
        typer.Option("--expected-pay", help="'AMOUNT CURRENCY [INTERVAL]' or 'clear'."),
    ] = None,
    relocate: Annotated[
        bool | None, typer.Option("--relocate/--no-relocate", help="Willing to relocate.")
    ] = None,
    preferred_cities: Annotated[
        str | None, typer.Option("--preferred-cities", help="Comma-separated cities.")
    ] = None,
    answer: Annotated[
        list[str] | None,
        typer.Option(
            "--answer",
            help="KEY=VALUE standing answer, repeatable (eeo_default, eeo_gender, "
            "gdpr_consent or a question's text); an empty VALUE removes it.",
        ),
    ] = None,
    skill_years_opt: Annotated[
        list[str] | None,
        typer.Option(
            "--skill-years",
            help="SKILL=YEARS, repeatable, for skills already in your fact bank; an empty "
            "YEARS clears it.",
        ),
    ] = None,
) -> None:
    """Edit the profile and standing answers; saves a new version (ON3, ON4, ON11)."""
    root = _root(data_dir)
    profiles = FileProfileStore(root)
    banks = FileFactBankProvider(root)
    current = asyncio.run(profiles.latest(member_id))
    bank = asyncio.run(banks.latest(member_id))
    try:
        changes, years = _read_document(file) if file is not None else ({}, {})
        contact = {
            key: value
            for key, value in {
                "full_name": name,
                "email": email,
                "phone": phone,
                "city": city,
                "country": country.upper() if country else None,
            }.items()
            if value is not None
        }
        if contact:
            given = changes.get("contact")
            base_contact: Mapping[str, object] = (
                cast("Mapping[str, object]", given) if isinstance(given, Mapping) else {}
            )
            changes["contact"] = {**base_contact, **contact}
        draft = edited_profile(current, member_id, changes) if changes else current
        if work_auth:
            changes["work_authorization"] = _authorizations(draft, work_auth)
        if notice_days is not None:
            changes["notice_period_days"] = notice_days
        if current_pay is not None:
            changes["current_pay"] = parse_pay(current_pay, label="--current-pay")
        if expected_pay is not None:
            changes["expected_pay"] = parse_pay(expected_pay, label="--expected-pay")
        if relocate is not None:
            changes["willing_to_relocate"] = relocate
        if preferred_cities is not None:
            cities = [c.strip() for c in preferred_cities.split(",")]
            changes["preferred_cities"] = [c for c in cities if c]
        if answer:
            updates = {answer_key(k): v for k, v in _key_values(answer, "--answer")}
            base = draft.standing_answers if draft is not None else {}
            changes["standing_answers"] = with_answers(base, updates)
        years.update(_years(skill_years_opt or []))
        # Years alone change only the fact bank: no profile is needed for that.
        profile = edited_profile(current, member_id, changes) if changes else current
        new_bank = _with_years(bank, years)
    except ValidationError as exc:
        problems = "; ".join(
            f"{'.'.join(str(p) for p in e['loc']) or 'profile'}: {e['msg']}" for e in exc.errors()
        )
        raise _fail(problems) from None
    except (ValueError, NotFound) as exc:
        raise _fail(str(exc)) from None
    _save(profiles, banks, current, profile, bank, new_bank)


def _with_years(bank: FactBank | None, years: Mapping[str, float | None]) -> FactBank | None:
    if not years:
        return bank
    if bank is None:
        msg = "no fact bank yet: import your resume first ('snoozehire profile import --save')"
        raise NotFound(msg)
    return with_skill_years(bank, years)


def _save(
    profiles: FileProfileStore,
    banks: FileFactBankProvider,
    current: Profile | None,
    profile: Profile | None,
    bank: FactBank | None,
    new_bank: FactBank | None,
) -> None:
    changed = False
    if bank is not None and new_bank is not None and fact_bank_changed(bank, new_bank):
        stored_bank = asyncio.run(banks.save(new_bank))
        typer.echo(f"saved fact bank version {stored_bank.version} (years per skill)", err=True)
        changed = True
    if profile is not None and profile_changed(current, profile):
        fields = ", ".join(changed_fields(current, profile))
        stored = asyncio.run(profiles.save(profile))
        typer.echo(f"saved profile version {stored.version} ({fields})", err=True)
        changed = True
    if not changed:
        typer.echo("nothing changed", err=True)
