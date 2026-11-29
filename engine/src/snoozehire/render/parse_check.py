"""Parse a rendered resume back with open parsers, the way an ATS would (C8, BF19).

PDF text comes from **pdfminer.six** (a different code path from the renderer); DOCX
text from python-docx. The check reports:

* ``extractable``: there is a real text layer (enough characters on every page, no
  unmapped glyphs such as ``(cid:12)`` or U+FFFD);
* ``reading_order_ok``: the name and email come first, and the section headings appear
  once each, in the expected order when one is given (multi-column layouts and text
  boxes usually break this);
* ``contact_found``: the email (and, when known, the name) can be read back;
* ``headings_found`` and ``issues`` (ligature glyphs, missing phone, page count).
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from pathlib import Path

from docx import Document
from pdfminer.high_level import extract_text as pdfminer_text
from pypdf import PdfReader

from snoozehire.contracts.resume import ContactInfo, ParseCheck
from snoozehire.scoring.ats import SECTION_ALIASES
from snoozehire.scoring.terms import fold

from .layout import RenderError

__all__ = ["LIGATURES", "ResumeParseChecker", "extract_text", "page_count"]

LIGATURES = ("\ufb00", "\ufb01", "\ufb02", "\ufb03", "\ufb04", "\ufb05", "\ufb06")
_EMAIL = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
_CID = re.compile(r"\(cid:\d+\)")


def extract_text(path: Path) -> str:
    """Plain text of a PDF (pdfminer.six), DOCX (python-docx) or text/Markdown file."""
    suffix = path.suffix.lower()
    if suffix == ".pdf":
        return pdfminer_text(str(path))
    if suffix == ".docx":
        doc = Document(str(path))
        parts = [p.text for p in doc.paragraphs]
        for table in doc.tables:
            for row in table.rows:
                parts.extend(cell.text for cell in row.cells)
        return "\n".join(parts)
    if suffix in {".txt", ".md", ".markdown", ".tex"}:
        return path.read_text("utf-8")
    msg = f"cannot extract text from {suffix or 'a file without extension'}"
    raise RenderError(msg)


def page_count(path: Path) -> int:
    """Pages in a PDF (pypdf)."""
    return len(PdfReader(str(path)).pages)


def _page_texts(path: Path) -> list[str]:
    return [pdfminer_text(str(path), page_numbers=[i]) for i in range(page_count(path))]


def _heading_positions(lines: Sequence[str]) -> list[tuple[int, str]]:
    found: list[tuple[int, str]] = []
    for index, raw in enumerate(lines):
        line = fold(raw.strip().strip("#*:").strip())
        if not line or len(line.split()) > 4:
            continue
        for section, aliases in SECTION_ALIASES.items():
            if line in aliases:
                found.append((index, section))
        if line in {"summary", "projects", "certifications", "awards", "open source"}:
            found.append((index, line))
    return found


def _digits(value: str) -> str:
    return re.sub(r"\D", "", value)


class ResumeParseChecker:
    """Implements :class:`~snoozehire.contracts.resume.ParseChecker` (C8, BF19).

    ``min_chars_per_page`` is the least text a page must carry to count as having a
    text layer; ``max_pages`` only adds an issue (a one-page resume is the goal).
    """

    def __init__(self, *, min_chars_per_page: int = 80, max_pages: int = 2) -> None:
        self.min_chars_per_page = min_chars_per_page
        self.max_pages = max_pages

    def check(
        self,
        path: Path,
        *,
        expected_contact: ContactInfo | None = None,
        expected_headings: Sequence[str] | None = None,
    ) -> ParseCheck:
        """Parse ``path`` back and report what an ATS would see."""
        issues: list[str] = []
        try:
            text = extract_text(path)
            pages = _page_texts(path) if path.suffix.lower() == ".pdf" else [text]
        except RenderError:
            raise
        except Exception as exc:  # parser failures are findings, not crashes (BF9)
            return ParseCheck(
                extractable=False,
                reading_order_ok=False,
                contact_found=False,
                issues=[f"could not parse the file: {type(exc).__name__}"],
            )
        extractable = bool(text.strip())
        for number, page in enumerate(pages, start=1):
            if len(page.strip()) < self.min_chars_per_page:
                extractable = False
                issues.append(f"page {number} has almost no text (image or text box?)")
        if _CID.search(text) or "\ufffd" in text:
            extractable = False
            issues.append("unmapped glyphs in the text layer: an ATS reads garbage")
        if any(lig in text for lig in LIGATURES):
            issues.append("ligature glyphs in the text layer: an ATS may misread words")
        if len(pages) > self.max_pages:
            issues.append(f"{len(pages)} pages: keep it to {self.max_pages} or fewer")

        lines = [ln for ln in text.splitlines() if ln.strip()]
        folded = fold(text)
        emails = _EMAIL.findall(text)
        contact_found = bool(emails)
        if expected_contact is not None:
            want = str(expected_contact.email).casefold()
            if want not in (e.casefold() for e in emails):
                contact_found = False
                issues.append("the email address cannot be read back")
            if fold(expected_contact.full_name) not in folded:
                contact_found = False
                issues.append("the name cannot be read back")
            if expected_contact.phone and _digits(expected_contact.phone) not in _digits(text):
                issues.append("the phone number cannot be read back")
        elif not emails:
            issues.append("no email address found")

        positions = _heading_positions(lines)
        headings = list(dict.fromkeys(name for _, name in positions))
        reading_order_ok = extractable
        head = "\n".join(lines[:6])
        if expected_contact is not None and fold(expected_contact.full_name) not in fold(head):
            reading_order_ok = False
            issues.append("the name is not at the top of the text")
        if emails and positions and text.find(emails[0]) > text.find(lines[positions[0][0]]):
            reading_order_ok = False
            issues.append("contact details come after the first section")
        if len(headings) != len(positions):
            reading_order_ok = False
            issues.append("a section heading appears more than once")
        if expected_headings:
            wanted = [_canonical_heading(h) for h in expected_headings]
            seen = [h for h in headings if h in wanted]
            if seen != [h for h in wanted if h in headings]:
                reading_order_ok = False
                issues.append("section headings are out of order (columns or text boxes?)")
            missing = [h for h in wanted if h not in headings]
            if missing:
                issues.append("headings not found: " + ", ".join(missing))
        return ParseCheck(
            extractable=extractable,
            reading_order_ok=reading_order_ok,
            contact_found=contact_found,
            headings_found=headings,
            issues=issues,
        )


def _canonical_heading(name: str) -> str:
    folded = fold(name)
    for section, aliases in SECTION_ALIASES.items():
        if folded in aliases:
            return section
    return folded
