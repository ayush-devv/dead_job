"""Small HTML helpers for asserting what the engine's detectors will see."""

from __future__ import annotations

import re
from dataclasses import dataclass

from bs4 import BeautifulSoup, Tag

_SPACE = re.compile(r"\s+")


def soup(html: str) -> BeautifulSoup:
    """Parse ``html``."""
    return BeautifulSoup(html, "html.parser")


def attr(tag: Tag, name: str) -> str:
    """An attribute as a string ('' when missing)."""
    value = tag.get(name)
    if value is None:
        return ""
    return value if isinstance(value, str) else " ".join(value)


def text(html: str) -> str:
    """Visible-ish text with scripts and styles removed and whitespace collapsed."""
    doc = soup(html)
    for tag in doc.find_all(["script", "style"]):
        tag.decompose()
    return _SPACE.sub(" ", doc.get_text(" ")).strip()


@dataclass(frozen=True, slots=True)
class Control:
    """A button-like control."""

    tag: str
    type: str
    name: str
    form_action: str | None


def controls(html: str) -> list[Control]:
    """Every ``<button>`` and button-type ``<input>`` with its form's action."""
    found: list[Control] = []
    for tag in soup(html).select(
        "button, input[type=submit], input[type=button], input[type=image]"
    ):
        form = tag.find_parent("form")
        kind = attr(tag, "type").lower() or ("submit" if tag.name == "button" else "text")
        name = _SPACE.sub(" ", tag.get_text(" ")).strip() or attr(tag, "value")
        action = attr(form, "action") if isinstance(form, Tag) else None
        found.append(Control(tag.name or "", kind, name, action))
    return found


def submit_controls(html: str) -> list[Control]:
    """Controls that submit their form natively (``type=submit``/``image`` in a form)."""
    return [
        c for c in controls(html) if c.form_action is not None and c.type in {"submit", "image"}
    ]


def urls(html: str) -> list[str]:
    """Every ``href``, ``src`` and form ``action`` value."""
    doc = soup(html)
    values: list[str] = []
    for tag in doc.find_all(True):
        for name in ("href", "src", "action"):
            value = attr(tag, name)
            if value:
                values.append(value)
    return values


def headings(html: str) -> list[str]:
    """Text of every h1-h3."""
    return [
        _SPACE.sub(" ", h.get_text(" ")).strip() for h in soup(html).find_all(["h1", "h2", "h3"])
    ]


def form_token(html: str) -> str:
    """The hidden form token of the first form."""
    tag = soup(html).find("input", attrs={"name": "form_token"})
    assert isinstance(tag, Tag), "no form token on the page"
    return attr(tag, "value")
