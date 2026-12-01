"""Settings: caps, run window, autonomy switches and dry run (S1, S6, H4, H6, H10, G2),
the resume settings: tracks, output format and template (ON5, C2, C11), the member's
portal accounts (BF4, B5): host and login in the account table, the password and any
authenticator setup key straight into the vault, never shown or logged again (SEC1),
and the readers for codes texted to the member's phone (B4).

The whole config is re-validated on save; problems are shown next to the form and
nothing is stored until it is valid (G2). Caps can be lowered or raised only within the
schema's bounds. Changes apply on the next run (G1).
"""

from __future__ import annotations

import asyncio
import re
from datetime import time
from pathlib import Path

from fastapi import APIRouter, Depends, Request
from fastapi.responses import Response
from pydantic import SecretStr, ValidationError
from starlette.datastructures import FormData

from snoozehire.contracts.config import (
    BUILTIN_RESUME_TEMPLATE,
    AutonomyConfig,
    CapsConfig,
    SnoozeHireConfig,
)
from snoozehire.contracts.connectors import PortalAccount
from snoozehire.contracts.errors import SnoozeHireError
from snoozehire.contracts.resume import OutputFormat, ResumeTrack
from snoozehire.phone.messages import DEFAULT_MESSAGES_DB, MacMessagesReader

from ..audit import audit
from ..auth import CurrentUser, Principal, verify_csrf
from ..context import get_console
from ..ports import PortalAuthenticators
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

__all__ = ["CAP_FIELDS", "router"]

router = APIRouter(dependencies=[Depends(verify_csrf)])

_DEFAULT_CAPS = CapsConfig()
CAP_FIELDS: tuple[str, ...] = tuple(
    name
    for name in CapsConfig.model_fields
    if isinstance(getattr(_DEFAULT_CAPS, name), int | float)
)
"""Every numeric cap shown on the settings page (S1, S6, A8, O5, O7, R4). Per-source
overrides (``source_request_limits``) are a mapping: they stay in the config file, and
saving this form keeps them as they are."""

_AUTONOMY: tuple[str, ...] = tuple(AutonomyConfig.model_fields)
_WEEKDAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
_TRACK_FIELD = re.compile(r"^track\.(\d{1,2})\.")
_MAX_TRACKS = 20


async def _config(request: Request, member_id: str) -> SnoozeHireConfig:
    deps = get_console(request).deps
    return await deps.configs.load(member_id) or SnoozeHireConfig(member_id=member_id)


async def _accounts(request: Request, member_id: str) -> list[PortalAccount] | None:
    """The member's portal accounts, or None when this console has no account table."""
    book = get_console(request).deps.accounts
    return await book.list(member_id) if book is not None else None


async def _authenticator_hosts(
    request: Request, member_id: str, accounts: list[PortalAccount] | None
) -> set[str] | None:
    """Hosts of the accounts with an authenticator key, or None when this console
    cannot keep keys."""
    book = get_console(request).deps.accounts
    if accounts is None or not isinstance(book, PortalAuthenticators):
        return None
    return {a.host for a in accounts if await book.has_authenticator(member_id, a.host)}


def _check_messages(path: str | None) -> str | None:
    reader = MacMessagesReader(Path(path).expanduser() if path else DEFAULT_MESSAGES_DB)
    return reader.check()


async def _messages_status(config: SnoozeHireConfig) -> str | None:
    """Why this console's process cannot read Messages, or None when it can (or the
    reader is off: Messages is never touched then). Checked here, in the process that
    runs the engine: Full Disk Access is per app."""
    if not config.phone_codes.mac_messages:
        return None
    return await asyncio.to_thread(_check_messages, config.phone_codes.messages_db)


async def _site_approvals(request: Request, member_id: str) -> list[tuple[str, str]] | None:
    """``(employer site, allowed domain)`` pairs, or None when this console keeps none."""
    book = get_console(request).deps.site_approvals
    if book is None:
        return None
    sites = await book.all(member_id)
    return [(site, domain) for site in sorted(sites) for domain in sites[site]]


async def _page(
    request: Request,
    principal: Principal,
    config: SnoozeHireConfig,
    *,
    errors: list[str] | None = None,
    account_errors: list[str] | None = None,
    status_code: int = 200,
) -> Response:
    caps = config.caps.model_dump()
    autonomy = config.autonomy.model_dump()
    window = config.run_window
    tracks = config.resume.tracks
    accounts = await _accounts(request, principal.member_id)
    return render(
        request,
        "settings.html",
        {
            "config": config,
            "caps": [(name, caps[name]) for name in CAP_FIELDS],
            "autonomy": [(name, autonomy[name]) for name in _AUTONOMY],
            "window": window,
            "window_start": window.start.strftime("%H:%M") if window else "22:00",
            "window_end": window.end.strftime("%H:%M") if window else "06:00",
            "window_days": window.days if window else list(range(7)),
            "weekdays": list(enumerate(_WEEKDAYS)),
            "resume": config.resume,
            "track_rows": [*enumerate(tracks), (len(tracks), None)],
            "output_formats": [f.value for f in OutputFormat],
            "builtin_template": BUILTIN_RESUME_TEMPLATE,
            "errors": errors or [],
            "accounts": accounts,
            "authenticators": await _authenticator_hosts(request, principal.member_id, accounts),
            "account_errors": account_errors or [],
            "site_approvals": await _site_approvals(request, principal.member_id),
            "phone_codes": config.phone_codes,
            "messages_status": await _messages_status(config),
        },
        principal=principal,
        status_code=status_code,
    )


@router.get("/settings")
async def settings_page(request: Request, principal: CurrentUser) -> Response:
    """The settings form."""
    return await _page(request, principal, await _config(request, principal.member_id))


def _patch(config: SnoozeHireConfig, form: FormData) -> dict[str, object]:
    caps: dict[str, object] = {}
    for name in CAP_FIELDS:
        raw = form_str(form, f"caps.{name}")
        if raw:
            caps[name] = raw
    window: dict[str, object] | None = None
    if form_bool(form, "window.enabled"):
        start = form_str(form, "window.start") or "22:00"
        end = form_str(form, "window.end") or "06:00"
        window = {
            "start": _parse_time(start),
            "end": _parse_time(end),
            "timezone": form_str(form, "window.timezone") or config.timezone or "UTC",
            "days": [int(d) for d in form_list(form, "window.days") if d.isdigit()],
            "keep_awake": form_bool(form, "window.keep_awake"),
        }
    return {
        "caps": caps,
        "autonomy": {name: form_bool(form, f"autonomy.{name}") for name in _AUTONOMY},
        "run_window": window,
        "dry_run": form_bool(form, "dry_run"),
        "timezone": form_str(form, "timezone") or None,
    }


def _track(form: FormData, row: int, default: str) -> dict[str, object] | None:
    """One track row of the resume form, or None when it is empty or removed."""
    field = f"track.{row}"
    if form_bool(form, f"{field}.remove"):
        return None
    name = form_str(form, f"{field}.name", limit=100)
    track_id = form_str(form, f"{field}.id", limit=128) or _slug(name)
    if not name and not track_id:
        return None
    return ResumeTrack.model_validate(
        {
            "id": track_id,
            "name": name or track_id,
            "include_keywords": split_list(form_str(form, f"{field}.include")),
            "exclude_keywords": split_list(form_str(form, f"{field}.exclude")),
            "fact_ids": split_list(form_str(form, f"{field}.facts")),
            "default": default == str(row),
        }
    ).model_dump()


def _resume_patch(form: FormData) -> dict[str, object]:
    """The ``resume`` section from the resume form: format, template and tracks (ON5,
    C2, C11). A track row with no id and no name, or ticked "remove", is dropped; a row
    without an id gets one made from its name. Raises ValidationError on a bad row."""
    rows = sorted({int(m.group(1)) for key in form if (m := _TRACK_FIELD.match(key))})
    default = form_str(form, "track.default")
    tracks = [t for row in rows[:_MAX_TRACKS] if (t := _track(form, row, default)) is not None]
    return {
        "output_format": form_str(form, "resume.output_format") or OutputFormat.PDF.value,
        "template": form_str(form, "resume.template", limit=200) or BUILTIN_RESUME_TEMPLATE,
        "tracks": tracks,
    }


def _slug(name: str) -> str:
    """A track id made from its name: lower case, letters, digits and ``._-``."""
    return re.sub(r"[^a-z0-9._-]+", "-", name.lower()).strip("-.")[:128]


def _parse_time(value: str) -> time | str:
    try:
        return time.fromisoformat(value)
    except ValueError:
        return value  # the config validator reports it


@router.post("/settings")
async def save_settings(request: Request, principal: CurrentUser) -> Response:
    """Validate and save the settings (G2)."""
    config = await _config(request, principal.member_id)
    form = await request.form()
    try:
        new_config = updated_config(config, _patch(config, form))
    except ValidationError as exc:
        return await _page(request, principal, config, errors=config_errors(exc), status_code=422)
    before = config.model_dump(mode="json")
    after = new_config.model_dump(mode="json")
    changed = sorted(k for k in after if before.get(k) != after[k])
    await get_console(request).deps.configs.save(new_config)
    await audit(request, principal, "console.settings.update", details={"changed": [*changed]})
    flash(request, "Settings saved. They apply from the next run.", "ok")
    return see_other("/settings")


@router.post("/settings/resume")
async def save_resume_settings(request: Request, principal: CurrentUser) -> Response:
    """Validate and save the resume tracks, output format and template (ON5, C2, C11,
    G2). Only the ``resume`` section changes; the rest of the config is kept."""
    config = await _config(request, principal.member_id)
    form = await request.form()
    try:
        new_config = updated_config(config, {"resume": _resume_patch(form)})
    except ValidationError as exc:
        return await _page(request, principal, config, errors=config_errors(exc), status_code=422)
    await get_console(request).deps.configs.save(new_config)
    resume = new_config.resume
    await audit(
        request,
        principal,
        "console.settings.resume",
        details={
            "tracks": [t.id for t in resume.tracks],
            "output_format": resume.output_format.value,
            "template": resume.template,
        },
    )
    flash(request, "Resume settings saved. They apply from the next tailored job.", "ok")
    return see_other("/settings")


@router.post("/settings/accounts")
async def add_portal_account(request: Request, principal: CurrentUser) -> Response:
    """Store one of the member's existing portal accounts (BF4, B5). The password goes
    into the vault only; the page, the flash message and the audit log never carry it."""
    book = get_console(request).deps.accounts
    if book is None:
        flash(request, "Portal accounts are not available on this console.", "error")
        return see_other("/settings")
    form = await request.form()
    host = form_str(form, "account.host", limit=300)
    email = form_str(form, "account.email", limit=320) or None
    username = form_str(form, "account.username", limit=200) or None
    password = SecretStr(form_str(form, "account.password", limit=500))
    setup_key = form_str(form, "account.authenticator", limit=500)
    try:
        account = await book.add(
            principal.member_id, host, password=password, email=email, username=username
        )
    except ValidationError:
        problems = ["The e-mail address or user name is not valid."]
    except ValueError as exc:
        problems = [str(exc)[:200]]
    else:
        await audit(
            request,
            principal,
            "console.portal_account.add",
            target=account.host,
            details={"host": account.host, "login": "email" if account.email else "username"},
        )
        flash(
            request,
            f"Saved your account for {account.host}. The engine signs in with it when "
            "portal sign-in is switched on.",
            "ok",
        )
        if setup_key:
            await _save_authenticator(request, principal, account.host, setup_key)
        return see_other("/settings#portal-accounts")
    config = await _config(request, principal.member_id)
    return await _page(request, principal, config, account_errors=problems, status_code=422)


@router.post("/settings/accounts/remove")
async def remove_portal_account(request: Request, principal: CurrentUser) -> Response:
    """Forget one portal account and delete its password from the vault."""
    book = get_console(request).deps.accounts
    if book is None:
        flash(request, "Portal accounts are not available on this console.", "error")
        return see_other("/settings")
    form = await request.form()
    host = form_str(form, "host", limit=300)
    try:
        removed = await book.remove(principal.member_id, host)
    except ValueError:
        removed = False
    except SnoozeHireError:
        flash(request, "The vault did not delete the password; nothing was removed.", "error")
        return see_other("/settings#portal-accounts")
    if removed:
        await audit(
            request,
            principal,
            "console.portal_account.remove",
            target=host,
            details={"host": host},
        )
        flash(request, f"Removed the account for {host}.", "ok")
    else:
        flash(request, "There is no such portal account.", "error")
    return see_other("/settings#portal-accounts")


async def _save_authenticator(
    request: Request, principal: Principal, host: str, setup_key: str
) -> bool:
    """Keep ``setup_key`` for the account on ``host``; flashes the outcome. The key is
    never echoed, flashed or audited."""
    book = get_console(request).deps.accounts
    if not isinstance(book, PortalAuthenticators):
        flash(request, "Authenticator keys are not available on this console.", "error")
        return False
    try:
        await book.set_authenticator(principal.member_id, host, setup_key)
    except ValueError:
        flash(
            request,
            f"The authenticator key for {host[:120]} was not saved: paste the setup key "
            "(the text under the QR code) or the otpauth:// link of an account listed here.",
            "error",
        )
        return False
    except SnoozeHireError:
        flash(request, "The vault did not store the authenticator key.", "error")
        return False
    await audit(
        request,
        principal,
        "console.portal_account.authenticator_add",
        target=host,
        details={"host": host},
    )
    flash(
        request,
        f"Saved the authenticator key for {host}. The engine types that account's "
        "authenticator codes when the site asks for one.",
        "ok",
    )
    return True


@router.post("/settings/accounts/authenticator")
async def portal_authenticator(request: Request, principal: CurrentUser) -> Response:
    """Add or remove the authenticator setup key of one portal account (opt-in, B5)."""
    form = await request.form()
    host = form_str(form, "host", limit=300)
    if not form_bool(form, "authenticator.remove"):
        await _save_authenticator(
            request, principal, host, form_str(form, "authenticator.key", limit=500)
        )
        return see_other("/settings#portal-accounts")
    book = get_console(request).deps.accounts
    if not isinstance(book, PortalAuthenticators):
        flash(request, "Authenticator keys are not available on this console.", "error")
        return see_other("/settings#portal-accounts")
    try:
        removed = await book.remove_authenticator(principal.member_id, host)
    except ValueError:
        removed = False
    except SnoozeHireError:
        flash(request, "The vault did not delete the authenticator key.", "error")
        return see_other("/settings#portal-accounts")
    if removed:
        await audit(
            request,
            principal,
            "console.portal_account.authenticator_remove",
            target=host,
            details={"host": host},
        )
        flash(request, f"Removed the authenticator key for {host}.", "ok")
    else:
        flash(request, "There is no authenticator key for that account.", "error")
    return see_other("/settings#portal-accounts")


@router.post("/settings/phone-codes")
async def save_phone_codes(request: Request, principal: CurrentUser) -> Response:
    """Turn the readers for codes texted to the member's phone on or off (B4, G2)."""
    config = await _config(request, principal.member_id)
    form = await request.form()
    patch = {
        "phone_codes": {
            "mac_messages": form_bool(form, "phone.mac_messages"),
            "messages_db": config.phone_codes.messages_db,
            "forwarded_from": form_str(form, "phone.forwarded_from", limit=320) or None,
            "forwarded_subject": form_str(form, "phone.forwarded_subject", limit=60) or None,
        }
    }
    try:
        new_config = updated_config(config, patch)
    except ValidationError as exc:
        return await _page(request, principal, config, errors=config_errors(exc), status_code=422)
    await get_console(request).deps.configs.save(new_config)
    codes = new_config.phone_codes
    await audit(
        request,
        principal,
        "console.settings.phone_codes",
        details={"mac_messages": codes.mac_messages, "forwarded": codes.forwarded_from is not None},
    )
    flash(request, "Phone code settings saved. They apply from the next job.", "ok")
    return see_other("/settings#phone-codes")


@router.post("/settings/site-approvals/remove")
async def remove_site_approval(request: Request, principal: CurrentUser) -> Response:
    """Stop allowing one site for one employer (approve once, ADR-0005)."""
    book = get_console(request).deps.site_approvals
    if book is None:
        flash(request, "Allowed sites are not available on this console.", "error")
        return see_other("/settings")
    form = await request.form()
    site = form_str(form, "site", limit=253)
    domain = form_str(form, "domain", limit=253)
    if await book.revoke(principal.member_id, site, domain):
        await audit(
            request,
            principal,
            "console.site_approval.remove",
            target=site,
            details={"site": site, "domain": domain},
        )
        flash(request, f"{domain} is no longer allowed for {site}.", "ok")
    else:
        flash(request, "There is no such allowed site.", "error")
    return see_other("/settings#allowed-sites")
