"""Format-neutral resume layout shared by the PDF, DOCX and LaTeX renderers (C8, C11).

A :class:`~snoozehire.contracts.resume.TailoredResume` is a list of sections of plain
lines. The renderers need a little structure: which lines are entry headers (a role or
a degree with its dates), which are bullets and which are plain paragraphs. That is
decided here, from the text alone, the same way for every format.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path

from snoozehire.contracts.errors import SnoozeHireError
from snoozehire.contracts.resume import ContactInfo, OutputFormat, TailoredResume
from snoozehire.scoring.ats import find_date_ranges

__all__ = [
    "BUILTIN_TEMPLATE",
    "Block",
    "BlockKind",
    "RenderError",
    "contact_line",
    "layout",
    "output_path",
    "to_winansi",
]

BUILTIN_TEMPLATE = "builtin-ats"
"""Name of the built-in single-column ATS template (C8, C11)."""


class RenderError(SnoozeHireError):
    """A resume could not be rendered (missing toolchain, bad template, bad text)."""

    code = "render_failed"


class BlockKind(StrEnum):
    """How one resume line is laid out."""

    HEADER = "header"
    BULLET = "bullet"
    PARAGRAPH = "paragraph"


@dataclass(frozen=True, slots=True)
class Block:
    """One laid-out line."""

    kind: BlockKind
    text: str


@dataclass(frozen=True, slots=True)
class LaidOutSection:
    """A section heading with its blocks."""

    name: str
    blocks: tuple[Block, ...]


_PARAGRAPH_SECTIONS = frozenset(
    {
        "summary",
        "profile",
        "about",
        "objective",
        "skills",
        "technical skills",
        "cover letter",
        "why us",
    }
)


def _kind(section: str, text: str) -> BlockKind:
    if section.strip().casefold() in _PARAGRAPH_SECTIONS:
        return BlockKind.PARAGRAPH
    if find_date_ranges(text) and len(text) <= 140:
        return BlockKind.HEADER
    return BlockKind.BULLET


def layout(resume: TailoredResume) -> list[LaidOutSection]:
    """Sections with each line classified as header, bullet or paragraph."""
    return [
        LaidOutSection(
            name=section.name,
            blocks=tuple(Block(_kind(section.name, ln.text), ln.text) for ln in section.lines),
        )
        for section in resume.sections
        if section.lines
    ]


def contact_line(contact: ContactInfo) -> str:
    """``email | phone | city | link | link`` (plain text, so an ATS can read it)."""
    parts = [str(contact.email)]
    if contact.phone:
        parts.append(contact.phone)
    if contact.city:
        parts.append(contact.city)
    parts.extend(contact.links[k] for k in sorted(contact.links))
    return " | ".join(parts)


_WINANSI_MAP = {
    "\u2010": "-",
    "\u2011": "-",
    "\u2012": "-",
    "\u2212": "-",
    "\u2190": "<-",
    "\u2192": "->",
    "\u2194": "<->",
    "\u2264": "<=",
    "\u2265": ">=",
    "\u2248": "~",
    "\u223c": "~",  # tilde operator, "\u223c15 hours" (seen on a real resume)
    "\u2243": "~",
    "\u2245": "~",
    "\u2260": "!=",
    "\u20b9": "Rs.",  # Indian rupee sign
    "\u2215": "/",
    "\u2044": "/",
    "\u2219": "\u00b7",
    "\u25cf": "\u2022",
    "\u25aa": "\u2022",
    "\u2605": "*",
    "\u2713": "",
    "\u00a0": " ",
    "\u200b": "",
    "\ufeff": "",
}


def to_winansi(text: str) -> str:
    """``text`` limited to the WinAnsi (cp1252) set of the standard PDF fonts (C8).

    Known symbols are spelled out (``\u2265`` becomes ``>=``) and accents are kept when
    cp1252 has them. Anything else raises :class:`RenderError` instead of being dropped,
    because a silently dropped character can change a fact.
    """
    out: list[str] = []
    bad: list[str] = []
    for ch in text:
        mapped = _WINANSI_MAP.get(ch, ch)
        try:
            mapped.encode("cp1252")
        except UnicodeEncodeError:
            ascii_form = unicodedata.normalize("NFKD", ch).encode("ascii", "ignore").decode()
            if ascii_form.strip():
                mapped = ascii_form
            else:
                bad.append(ch)
                continue
        out.append(mapped)
    if bad:
        shown = ", ".join(f"U+{ord(c):04X}" for c in dict.fromkeys(bad))
        msg = (
            f"characters {shown} are not in the standard PDF fonts; configure a Unicode "
            "TrueType font for the renderer"
        )
        raise RenderError(msg)
    return "".join(out)


_SAFE = re.compile(r"[^A-Za-z0-9._-]+")


def _slug(value: str) -> str:
    return _SAFE.sub("-", value).strip("-.").lower()[:60] or "x"


def output_path(
    resume: TailoredResume, contact: ContactInfo, fmt: OutputFormat, out_dir: Path
) -> Path:
    """A safe file name inside ``out_dir`` (created when missing): no traversal, no
    characters that break on Windows (``:`` is allowed in IDs but not in file names)."""
    out_dir.mkdir(parents=True, exist_ok=True)
    base = out_dir.resolve()
    name = "-".join(
        [
            _slug(contact.full_name),
            _slug(resume.opportunity_id or "master"),
            f"r{resume.iteration}",
        ]
    )
    path = (base / f"{name}.{fmt.value}").resolve()
    if path.parent != base:
        msg = "output path escapes the output directory"
        raise RenderError(msg)
    return path
