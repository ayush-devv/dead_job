"""Jinja2 rendering for the testbed pages (autoescaped: page text is never markup)."""

from __future__ import annotations

from pathlib import Path

from fastapi.responses import HTMLResponse
from jinja2 import Environment, FileSystemLoader, StrictUndefined, select_autoescape

__all__ = ["TEMPLATES_DIR", "render", "render_text"]

TEMPLATES_DIR = Path(__file__).parent / "templates"

_ENV = Environment(
    loader=FileSystemLoader(TEMPLATES_DIR),
    autoescape=select_autoescape(default=True, default_for_string=True),
    undefined=StrictUndefined,
    trim_blocks=True,
    lstrip_blocks=True,
    keep_trailing_newline=True,
)


def render_text(template: str, /, **context: object) -> str:
    """Render ``template`` (a path under ``templates/``) to a string."""
    return _ENV.get_template(template).render(**context)


def render(template: str, status_code: int = 200, /, **context: object) -> HTMLResponse:
    """Render ``template`` as an HTML response."""
    return HTMLResponse(render_text(template, **context), status_code=status_code)
