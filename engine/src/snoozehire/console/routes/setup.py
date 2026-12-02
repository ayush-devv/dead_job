"""The setup wizard: resume, roles, cities, profile and standing answers, salary, past
applications, Claude token, Gmail, LinkedIn sign-in and alerts (ON1, ON3, ON4, ON6,
ON10, ON11, TM3, TM4, G1, G2, SEC1).

* The resume is read by script + AI (ON1). The script's facts are saved at upload; the
  facts the AI found (only those copied from the member's own lines) are listed with
  the refused ones and their reasons, and only the ones the member ticks are saved
  (``/setup/resume/confirm``). Before the Claude token is saved the AI cannot read;
  ``/setup/resume/ai`` lets it read the kept upload later.

* Each step saves straight into the member's config, **re-validated as a whole** (G2),
  so a bad value is reported on the page and nothing half-valid is stored.
* Secrets (the Claude token, the Gmail app password) go only into the vault through
  :class:`SecretStore.put`. They are never echoed back, logged or audited; the console
  never reads a secret back (SEC1, TM6).
* The profile step (:mod:`..profile_form`) records contact details, work authorization
  per country (the BF13 screening filter skips every job in a country without one),
  notice period, pay, relocation, years per skill and the EEO answers. Each change is
  saved as a new profile (and, for years, fact-bank) version (ON11); it is required,
  and it is also where the member edits their profile later.
* LinkedIn sign-in is done by the member themself: in server mode through the noVNC view
  of their own worker browser, on a laptop in the local headed browser (TM4).
* Past applications (ON10): a CSV export or a pasted list is imported into the member's
  store, so the A8 cooldown and dedup never re-apply to them. Re-importing the same list
  changes nothing; only the counts are audited.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import PurePath

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import Response
from pydantic import EmailStr, SecretStr, TypeAdapter, ValidationError
from starlette.datastructures import FormData, UploadFile

from snoozehire.contracts._base import utc_now
from snoozehire.contracts.config import (
    RemoteMode,
    RoleFamily,
    RunMode,
    SnoozeHireConfig,
    UnknownLocationPolicy,
)
from snoozehire.contracts.connectors import SecretRef
from snoozehire.contracts.jobs import POST_SUBMIT_STATES, SalaryInterval, SourceKind
from snoozehire.contracts.resume import ImportFormat, Level
from snoozehire.discovery.history_import import (
    HistoryParseResult,
    import_prior_history,
    parse_history_csv,
    parse_history_text,
)
from snoozehire.profile.editing import profile_changed

from ..audit import audit
from ..auth import CurrentUser, Principal, verify_csrf
from ..context import ConsoleDeps, get_console
from ..numbers import ConfigRegisteredNumbers
from ..profile_form import (
    ProfileFormError,
    parse_profile_form,
    profile_context,
    stored_values,
    submitted_values,
)
from ..web import (
    config_errors,
    flash,
    form_bool,
    form_list,
    form_str,
    render,
    see_other,
    split_list,
    updated_config,
)

__all__ = [
    "CLAUDE_TOKEN_SECRET",
    "CONSOLE_SEARCH",
    "STEPS",
    "Step",
    "router",
]

router = APIRouter(dependencies=[Depends(verify_csrf)])

CLAUDE_TOKEN_SECRET = "claude/token"  # noqa: S105 - a vault path, not a secret
"""Vault name of the member's Claude Code token (TM3)."""

CONSOLE_SEARCH = "console"
"""Name of the saved search the wizard manages (A1)."""


@dataclass(frozen=True, slots=True)
class Step:
    """One wizard step."""

    slug: str
    title: str
    required: bool


STEPS: tuple[Step, ...] = (
    Step("resume", "Upload your resume", True),
    Step("roles", "Roles you want", True),
    Step("locations", "Cities and remote", True),
    Step("profile", "Profile and standing answers", True),
    Step("salary", "Salary floor", False),
    Step("history", "Past applications", False),
    Step("claude", "Claude Code token", True),
    Step("gmail", "Gmail", False),
    Step("linkedin", "LinkedIn sign-in", True),
    Step("naukri", "Naukri (optional)", False),
    Step("alerts", "Alerts and sheet", False),
)
_BY_SLUG = {s.slug: s for s in STEPS}

_EXTENSIONS: dict[str, ImportFormat] = {
    ".pdf": ImportFormat.PDF,
    ".docx": ImportFormat.DOCX,
    ".tex": ImportFormat.LATEX,
    ".md": ImportFormat.MARKDOWN,
    ".markdown": ImportFormat.MARKDOWN,
    ".txt": ImportFormat.TEXT,
}
_HISTORY_EXTENSIONS = frozenset({".csv", ".txt"})
_HISTORY_PASTE_LIMIT = 200_000
_TOKEN = re.compile(r"^[A-Za-z0-9._~+/=-]{20,400}$")
_APP_PASSWORD = re.compile(r"^[A-Za-z]{16}$")
_EMAIL: TypeAdapter[EmailStr] = TypeAdapter(EmailStr)


class _StepError(Exception):
    def __init__(self, errors: list[str]) -> None:
        super().__init__("; ".join(errors))
        self.errors = errors


async def _config(deps: ConsoleDeps, member_id: str) -> SnoozeHireConfig:
    return await deps.configs.load(member_id) or SnoozeHireConfig(member_id=member_id)


async def _profile_done(deps: ConsoleDeps, member_id: str) -> bool:
    """A saved profile with work authorization for at least one country (BF13)."""
    if deps.profiles is None:
        return False
    profile = await deps.profiles.latest(member_id)
    return profile is not None and bool(profile.work_authorization)


async def _status(deps: ConsoleDeps, member_id: str, config: SnoozeHireConfig) -> dict[str, bool]:
    # Local checks only: a mailbox login and a model call took ~8 s on every setup click.
    health = {h.name: h.ok for h in await deps.health.check(member_id, live=False)}
    mail_secret = SecretRef(member_id=member_id, name=config.mail.app_password_secret)
    submitted = await deps.store.list_for_member(member_id, states=POST_SUBMIT_STATES, limit=500)
    imported = any(
        ref.source is SourceKind.PRIOR_HISTORY for o in submitted for ref in o.posting.source_refs
    )
    return {
        "resume": await deps.resumes.latest(member_id) is not None,
        "roles": bool(config.searches),
        "locations": bool(config.locations.cities or config.locations.countries),
        "profile": await _profile_done(deps, member_id),
        "salary": config.screening.pay_floor is not None,
        "history": imported,
        "claude": await deps.secrets.exists(
            SecretRef(member_id=member_id, name=CLAUDE_TOKEN_SECRET)
        ),
        "gmail": config.mail.enabled and await deps.secrets.exists(mail_secret),
        "linkedin": health.get("linkedin", False),
        "naukri": health.get("naukri", False) and config.naukri.enabled,
        "naukri_signed_in": health.get("naukri", False),
        "alerts": bool(config.notify.whatsapp_number) or config.sheet.sync_enabled,
    }


def _next_url(slug: str) -> str:
    slugs = [s.slug for s in STEPS]
    index = slugs.index(slug)
    return f"/setup/{slugs[index + 1]}" if index + 1 < len(slugs) else "/setup"


@router.get("/setup")
async def setup_index(request: Request, principal: CurrentUser) -> Response:
    """The wizard checklist."""
    deps = get_console(request).deps
    config = await _config(deps, principal.member_id)
    status = await _status(deps, principal.member_id, config)
    done = all(status[s.slug] for s in STEPS if s.required)
    return render(
        request,
        "setup/index.html",
        {"steps": STEPS, "status": status, "done": done},
        principal=principal,
    )


async def _step_context(
    request: Request,
    principal: Principal,
    step: Step,
    config: SnoozeHireConfig,
    form: FormData | None = None,
) -> dict[str, object]:
    """The template context; ``form`` is the rejected submission (shown again)."""
    console = get_console(request)
    deps = console.deps
    search = next((s for s in config.searches if s.name == CONSOLE_SEARCH), None)
    context: dict[str, object] = {
        "step": step,
        "steps": STEPS,
        "config": config,
        "status": await _status(deps, principal.member_id, config),
        "errors": [],
        "keywords": ", ".join(search.keywords) if search else "",
        "role_families": list(RoleFamily),
        "levels": list(Level),
        "remote_modes": list(RemoteMode),
        "unknown_policies": list(UnknownLocationPolicy),
        "intervals": list(SalaryInterval),
    }
    if step.slug in {"resume", "history"}:
        context["max_mb"] = console.settings.max_upload_bytes // (1024 * 1024)
    if step.slug == "resume":
        context["summary"] = await deps.resumes.latest(principal.member_id)
    if step.slug == "profile":
        member_id = principal.member_id
        profile = await deps.profiles.latest(member_id) if deps.profiles else None
        bank = await deps.fact_banks.latest(member_id) if deps.fact_banks else None
        values = submitted_values(form) if form is not None else None
        context["available"] = deps.profiles is not None
        context.update(
            profile_context(
                values or stored_values(profile, bank, config),
                profile=profile,
                bank=bank,
                config=config,
            )
        )
    if step.slug in {"linkedin", "naukri"}:
        laptop = console.settings.mode is RunMode.LAPTOP
        context["novnc_url"] = None if laptop else console.settings.novnc_url(principal.member_id)
        context["can_launch"] = laptop and deps.sign_in is not None
    return context


@router.get("/setup/{slug}")
async def setup_step(request: Request, principal: CurrentUser, slug: str) -> Response:
    """One wizard step's form."""
    step = _BY_SLUG.get(slug)
    if step is None:
        raise HTTPException(status_code=404)
    config = await _config(get_console(request).deps, principal.member_id)
    context = await _step_context(request, principal, step, config)
    return render(request, f"setup/{slug}.html", context, principal=principal)


@router.post("/setup/linkedin/open")
async def open_linkedin(request: Request, principal: CurrentUser) -> Response:
    """Laptop: open LinkedIn's sign-in page in the member's own browser (TM4)."""
    deps = get_console(request).deps
    if deps.sign_in is None:
        flash(request, "The local browser is not available in this mode.", "error")
        return see_other("/setup/linkedin")
    message = await deps.sign_in.open_sign_in(principal.member_id, "linkedin")
    await audit(request, principal, "console.setup.linkedin_open")
    flash(request, message, "info")
    return see_other("/setup/linkedin")


@router.post("/setup/naukri/open")
async def open_naukri(request: Request, principal: CurrentUser) -> Response:
    """Laptop: open Naukri's sign-in page in the member's own browser (TM4); the member
    signs in themself, SnoozeHire never sees the password."""
    deps = get_console(request).deps
    if deps.sign_in is None:
        flash(request, "The local browser is not available in this mode.", "error")
        return see_other("/setup/naukri")
    message = await deps.sign_in.open_sign_in(principal.member_id, "naukri")
    await audit(request, principal, "console.setup.naukri_open")
    flash(request, message, "info")
    return see_other("/setup/naukri")


@router.post("/setup/resume/ai")
async def read_resume_with_ai(request: Request, principal: CurrentUser) -> Response:
    """Let the AI read the latest upload again, e.g. once the Claude token is saved
    (ON1); what it finds waits on the resume page for the member to confirm."""
    deps = get_console(request).deps
    try:
        summary = await deps.resumes.read_with_ai(principal.member_id)
    except LookupError as exc:
        flash(request, str(exc), "error")
        return see_other("/setup/resume")
    await audit(
        request,
        principal,
        "console.resume.ai_read",
        details={
            "ran": summary.ai_ran,
            "proposed": len(summary.ai_facts),
            "refused": len(summary.ai_rejected),
        },
    )
    return see_other("/setup/resume")


@router.post("/setup/resume/confirm")
async def confirm_resume_facts(request: Request, principal: CurrentUser) -> Response:
    """Save the AI facts the member ticked; the others are dropped (ON1). Only counts
    are audited, never fact text."""
    deps = get_console(request).deps
    form = await request.form()
    discard = form_str(form, "action") == "discard"
    keep: list[str] = [] if discard else form_list(form, "keep")
    pending = await deps.resumes.latest(principal.member_id)
    offered = len(pending.ai_facts) if pending is not None else 0
    try:
        summary = await deps.resumes.confirm_ai(principal.member_id, keep)
    except LookupError as exc:
        flash(request, str(exc), "error")
        return see_other("/setup/resume")
    await audit(
        request,
        principal,
        "console.resume.confirm",
        details={"offered": offered, "kept": summary.ai_added},
    )
    if summary.ai_added:
        flash(
            request,
            f"Added {summary.ai_added} fact(s) the AI found; fact bank version "
            f"{summary.fact_bank_version} saved.",
            "ok",
        )
    else:
        flash(request, "No facts from the AI were added.", "info")
    return see_other(_next_url("resume"))


@router.post("/setup/{slug}")
async def save_step(request: Request, principal: CurrentUser, slug: str) -> Response:
    """Validate and save one step, then go to the next (a resume whose AI facts wait
    for the member stays on the resume page)."""
    step = _BY_SLUG.get(slug)
    if step is None:
        raise HTTPException(status_code=404)
    deps = get_console(request).deps
    config = await _config(deps, principal.member_id)
    form = await request.form()
    try:
        fields = await _save(request, principal, slug, config, form)
    except _StepError as exc:
        context = await _step_context(request, principal, step, config, form)
        context["errors"] = exc.errors
        return render(request, f"setup/{slug}.html", context, principal=principal, status_code=422)
    await audit(request, principal, f"console.setup.{slug}", details={"fields": [*fields]})
    flash(request, f"Saved: {step.title}.", "ok")
    if slug == "resume":
        summary = await deps.resumes.latest(principal.member_id)
        if summary is not None and (summary.ai_facts or summary.ai_rejected):
            return see_other("/setup/resume")
    return see_other(_next_url(slug))


async def _save(
    request: Request, principal: Principal, slug: str, config: SnoozeHireConfig, form: FormData
) -> list[str]:
    """Apply one step; returns the names of the fields it changed (never values)."""
    deps = get_console(request).deps
    if slug == "resume":
        return await _save_resume(request, principal, form)
    if slug == "history":
        return await _save_history(request, principal, form)
    if slug == "profile":
        return await _save_profile(request, principal, form)
    if slug == "claude":
        token = form_str(form, "token", limit=1000)
        if not _TOKEN.fullmatch(token):
            msg = "Paste the token printed by 'claude setup-token' (one line, no spaces)."
            raise _StepError([msg])
        ref = SecretRef(member_id=principal.member_id, name=CLAUDE_TOKEN_SECRET)
        await deps.secrets.put(ref, SecretStr(token))
        return ["claude_token"]
    if slug == "linkedin":
        return ["linkedin_confirmed"]
    if slug == "naukri":
        enabled = form_bool(form, "enabled")
        if enabled and not (await _status(deps, principal.member_id, config))["naukri_signed_in"]:
            raise _StepError(["Sign in to Naukri first, then turn applying on."])
        await deps.configs.save(updated_config(config, {"naukri": {"enabled": enabled}}))
        return ["naukri.enabled"]
    patch, fields = _patch_for(slug, config, form)
    try:
        new_config = updated_config(config, patch)
    except ValidationError as exc:
        raise _StepError(config_errors(exc)) from None
    if slug == "gmail":
        password = form_str(form, "app_password", limit=100).replace(" ", "")
        if not _APP_PASSWORD.fullmatch(password):
            raise _StepError(["The Gmail app password is 16 letters (spaces are fine)."])
        ref = SecretRef(member_id=principal.member_id, name=new_config.mail.app_password_secret)
        await deps.secrets.put(ref, SecretStr(password))
        fields.append("mail_app_password")
    number = new_config.notify.whatsapp_number
    if slug == "alerts" and number:
        registry = ConfigRegisteredNumbers(members=deps.members, configs=deps.configs)
        others = [m for m in await registry.holders(number) if m != principal.member_id]
        if others:
            raise _StepError(["That WhatsApp number is already registered by another member."])
    await deps.configs.save(new_config)
    return fields


async def _save_resume(request: Request, principal: Principal, form: FormData) -> list[str]:
    console = get_console(request)
    upload = form.get("resume")
    if not isinstance(upload, UploadFile) or not upload.filename:
        raise _StepError(["Choose a resume file to upload."])
    name = PurePath(upload.filename.replace("\\", "/")).name[:200]
    fmt = _EXTENSIONS.get(PurePath(name).suffix.lower())
    if fmt is None:
        raise _StepError(["Upload a PDF, DOCX, LaTeX (.tex), Markdown or text file."])
    limit = console.settings.max_upload_bytes
    content = await upload.read(limit + 1)
    if len(content) > limit:
        raise _StepError([f"The file is larger than {limit // (1024 * 1024)} MB."])
    if not content:
        raise _StepError(["The file is empty."])
    if fmt is ImportFormat.PDF and not content.startswith(b"%PDF-"):
        raise _StepError(["That file is not a PDF."])
    if fmt is ImportFormat.DOCX and not content.startswith(b"PK\x03\x04"):
        raise _StepError(["That file is not a DOCX document."])
    try:
        summary = await console.deps.resumes.import_resume(principal.member_id, name, content, fmt)
    except ValueError as exc:
        raise _StepError([f"Could not read the resume: {exc}"]) from None
    await audit(
        request,
        principal,
        "console.resume.import",
        target=summary.file_name,
        details={
            "format": fmt.value,
            "bytes": len(content),
            "facts": summary.facts,
            "ai_ran": summary.ai_ran,
            "ai_proposed": len(summary.ai_facts),
            "ai_refused": len(summary.ai_rejected),
        },
    )
    return ["resume"]


async def _save_profile(request: Request, principal: Principal, form: FormData) -> list[str]:
    """Save the profile step as a new profile version, and the years per skill as a new
    fact-bank version, only when they changed (ON11); returns the changed field names."""
    deps = get_console(request).deps
    if deps.profiles is None:
        raise _StepError(["Profiles are not available on this console."])
    member_id = principal.member_id
    current = await deps.profiles.latest(member_id)
    bank = await deps.fact_banks.latest(member_id) if deps.fact_banks else None
    try:
        edit = parse_profile_form(form, member_id=member_id, current=current, bank=bank)
    except ProfileFormError as exc:
        raise _StepError(exc.errors) from None
    fields = list(edit.fields)
    if edit.fact_bank is not None and deps.fact_banks is not None:
        await deps.fact_banks.save(edit.fact_bank)
        fields.append("fact_bank.skill_years")
    if profile_changed(current, edit.profile):
        saved = await deps.profiles.save(edit.profile)
        flash(request, f"Profile version {saved.version} saved; earlier versions are kept.", "info")
    elif not fields:
        flash(request, "Nothing changed in your profile.", "info")
    return fields


async def _history_upload(request: Request, form: FormData) -> HistoryParseResult | None:
    upload = form.get("history")
    if not isinstance(upload, UploadFile) or not upload.filename:
        return None
    name = PurePath(upload.filename.replace("\\", "/")).name[:200]
    suffix = PurePath(name).suffix.lower()
    if suffix not in _HISTORY_EXTENSIONS:
        raise _StepError(["Upload a CSV export or a text file with one application per line."])
    limit = get_console(request).settings.max_upload_bytes
    content = await upload.read(limit + 1)
    if len(content) > limit:
        raise _StepError([f"The file is larger than {limit // (1024 * 1024)} MB."])
    try:
        text = content.decode("utf-8")
    except UnicodeDecodeError:
        raise _StepError(["The file is not UTF-8 text."]) from None
    return parse_history_csv(text) if suffix == ".csv" else parse_history_text(text)


async def _save_history(request: Request, principal: Principal, form: FormData) -> list[str]:
    """Import past applications (ON10) from an uploaded file or a pasted list."""
    parsed = await _history_upload(request, form)
    if parsed is None:
        pasted = form_str(form, "pasted", limit=_HISTORY_PASTE_LIMIT)
        if not pasted:
            raise _StepError(["Upload a file or paste your past applications, one per line."])
        parsed = parse_history_text(pasted)
    if not parsed.records:
        raise _StepError(parsed.errors[:20] or ["No applications found."])
    deps = get_console(request).deps
    report = await import_prior_history(
        deps.store, principal.member_id, parsed.records, now=utc_now()
    )
    await audit(
        request,
        principal,
        "console.history.import",
        details={
            "created": report.created,
            "merged": report.merged,
            "unchanged": report.unchanged,
            "skipped": len(parsed.errors),
        },
    )
    skipped = f"; {len(parsed.errors)} line(s) skipped" if parsed.errors else ""
    flash(
        request,
        f"Imported {report.created} new and {report.merged} updated past application(s)"
        f"{skipped}. SnoozeHire will not apply to them again.",
        "info",
    )
    return ["history"]


def _patch_for(
    slug: str, config: SnoozeHireConfig, form: FormData
) -> tuple[dict[str, object], list[str]]:
    if slug == "roles":
        keywords = split_list(form_str(form, "keywords"))
        levels = form_list(form, "levels")
        years = form_str(form, "years_ceiling")
        search: dict[str, object] = {
            "name": CONSOLE_SEARCH,
            "keywords": keywords,
            "levels": levels,
            "locations": list(config.locations.cities),
        }
        others = [s.model_dump() for s in config.searches if s.name != CONSOLE_SEARCH]
        screening: dict[str, object] = {
            "role_families": form_list(form, "role_families") or list(RoleFamily),
            "levels": levels,
            "years_ceiling": years or None,
        }
        return {"searches": [*others, search], "screening": screening}, [
            "searches",
            "screening.role_families",
            "screening.levels",
            "screening.years_ceiling",
        ]
    if slug == "locations":
        cities = split_list(form_str(form, "cities"))
        locations: dict[str, object] = {
            "cities": cities,
            "countries": split_list(form_str(form, "countries")),
            "remote": form_str(form, "remote") or RemoteMode.IN_COUNTRY.value,
            "unknown_location": form_str(form, "unknown_location")
            or UnknownLocationPolicy.PARK.value,
        }
        searches = [
            {**s.model_dump(), "locations": cities} if s.name == CONSOLE_SEARCH else s.model_dump()
            for s in config.searches
        ]
        return {"locations": locations, "searches": searches}, ["locations"]
    if slug == "salary":
        amount = form_str(form, "min_amount").replace(",", "")
        floor: dict[str, object] | None = None
        if amount:
            floor = {
                "min_amount": amount,
                "currency": form_str(form, "currency").upper(),
                "interval": form_str(form, "interval") or SalaryInterval.YEAR.value,
            }
        return {"screening": {"pay_floor": floor}}, ["screening.pay_floor"]
    if slug == "gmail":
        address = form_str(form, "address", limit=254)
        try:
            _EMAIL.validate_python(address)
        except ValidationError:
            raise _StepError(["Enter your Gmail address."]) from None
        return {"mail": {"enabled": True, "address": address}}, ["mail.enabled", "mail.address"]
    if slug == "alerts":
        number = form_str(form, "whatsapp_number").replace(" ", "")
        sheet_id = form_str(form, "google_sheet_id", limit=200)
        patch: dict[str, object] = {
            "notify": {
                "whatsapp_number": number or None,
                "email_digest": form_bool(form, "email_digest"),
                "digest_hour": form_str(form, "digest_hour") or config.notify.digest_hour,
            },
            "sheet": {
                "google_sheet_id": sheet_id or None,
                "sync_enabled": form_bool(form, "sync_enabled"),
            },
        }
        return patch, ["notify", "sheet"]
    raise HTTPException(status_code=404)
