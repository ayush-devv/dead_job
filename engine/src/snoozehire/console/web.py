"""Rendering, flash messages, redirects and form parsing shared by the console routes."""

from __future__ import annotations

from collections.abc import Mapping
from typing import cast

from fastapi import Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from pydantic import ValidationError
from starlette.datastructures import FormData

from snoozehire.contracts.config import SnoozeHireConfig

from .auth import Principal, ensure_csrf
from .context import get_console

__all__ = [
    "action_reply",
    "config_errors",
    "deep_merge",
    "flash",
    "form_bool",
    "form_list",
    "form_str",
    "is_htmx",
    "render",
    "safe_next",
    "see_other",
    "split_list",
    "updated_config",
    "wants_json",
]

_FLASH = "flash"


def flash(request: Request, message: str, level: str = "info") -> None:
    """Queue a one-time message for the next page (``info``, ``ok`` or ``error``)."""
    queued = request.session.get(_FLASH)
    items: list[dict[str, str]] = (
        cast("list[dict[str, str]]", queued) if isinstance(queued, list) else []
    )
    items.append({"level": level, "message": message[:500]})
    request.session[_FLASH] = items[-5:]


def _pop_flashes(request: Request) -> list[dict[str, str]]:
    queued = request.session.pop(_FLASH, None)
    return cast("list[dict[str, str]]", queued) if isinstance(queued, list) else []


def is_htmx(request: Request) -> bool:
    """True for requests sent by HTMX (they get partial HTML back)."""
    return request.headers.get("hx-request") == "true"


def wants_json(request: Request) -> bool:
    """True for a script on a console page (the live view) asking for ``{ok, message}``
    instead of a redirect. It still sends the CSRF token like any form."""
    return "application/json" in request.headers.get("accept", "").lower()


def action_reply(message: str, *, ok: bool) -> JSONResponse:
    """An action's result for :func:`wants_json` callers; never cached."""
    return JSONResponse(
        {"ok": ok, "message": message[:500]},
        status_code=200 if ok else 409,
        headers={"Cache-Control": "no-store"},
    )


def render(
    request: Request,
    template: str,
    context: Mapping[str, object] | None = None,
    *,
    principal: Principal | None = None,
    status_code: int = 200,
) -> HTMLResponse:
    """Render ``template`` with the common context (CSRF token, flashes, principal)."""
    console = get_console(request)
    base: dict[str, object] = {
        "csrf_token": ensure_csrf(request),
        "flashes": _pop_flashes(request),
        "principal": principal,
        "htmx": console.htmx,
        "mode": console.settings.mode.value,
        "path": request.url.path,
    }
    base.update(context or {})
    return console.templates.TemplateResponse(request, template, base, status_code=status_code)


def see_other(url: str) -> RedirectResponse:
    """A 303 redirect (post/redirect/get)."""
    return RedirectResponse(url, status_code=303)


def safe_next(target: str | None, default: str = "/") -> str:
    """Only allow local absolute paths as a post-login redirect (no open redirect)."""
    if not target or not target.startswith("/") or target.startswith("//") or "\\" in target:
        return default
    return target


def form_str(form: FormData, name: str, default: str = "", *, limit: int = 2000) -> str:
    """A stripped text field (``default`` when missing or a file)."""
    value = form.get(name)
    return value.strip()[:limit] if isinstance(value, str) else default


def form_bool(form: FormData, name: str) -> bool:
    """A checkbox."""
    return form_str(form, name).lower() in {"on", "true", "1", "yes"}


def form_list(form: FormData, name: str) -> list[str]:
    """Every text value of a multi-valued field (checkbox groups)."""
    return [v.strip() for v in form.getlist(name) if isinstance(v, str) and v.strip()]


def split_list(text: str, *, limit: int = 50) -> list[str]:
    """Split a comma- or newline-separated field, dropping blanks and duplicates."""
    seen: dict[str, None] = {}
    for part in text.replace("\n", ",").split(","):
        item = part.strip()
        if item and item.lower() not in {k.lower() for k in seen}:
            seen[item] = None
    return list(seen)[:limit]


def deep_merge(base: Mapping[str, object], patch: Mapping[str, object]) -> dict[str, object]:
    """Merge ``patch`` into ``base`` recursively (dict values merge, others replace)."""
    merged = dict(base)
    for key, value in patch.items():
        current = merged.get(key)
        if isinstance(current, dict) and isinstance(value, dict):
            merged[key] = deep_merge(
                cast("dict[str, object]", current), cast("dict[str, object]", value)
            )
        else:
            merged[key] = value
    return merged


def updated_config(config: SnoozeHireConfig, patch: Mapping[str, object]) -> SnoozeHireConfig:
    """Apply ``patch`` and **re-validate** the whole config (G2); raises ValidationError."""
    return SnoozeHireConfig.model_validate(deep_merge(config.model_dump(), patch))


def config_errors(exc: ValidationError) -> list[str]:
    """Readable ``field: problem`` lines for a failed config update (G2)."""
    lines: list[str] = []
    for error in exc.errors():
        where = ".".join(str(part) for part in error["loc"]) or "config"
        lines.append(f"{where}: {error['msg']}")
    return lines
