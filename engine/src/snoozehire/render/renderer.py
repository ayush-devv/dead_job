"""The resume renderer: picks the template, writes the file, hashes it and parse-checks
it (C8, C10, C11, BF19).

``template`` is ``None`` or ``"builtin-ats"`` for the built-in template, or the path of
the member's own ``.docx`` (DOCX output) or ``.tex`` (PDF output) template. Every
output is parsed back (C8 applies to every format) and the result is stored on the
artifact.
"""

from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Protocol

from snoozehire.contracts.resume import (
    ContactInfo,
    OutputFormat,
    ParseCheck,
    ResumeArtifact,
    TailoredResume,
)

from .latex import LatexTemplate
from .layout import BUILTIN_TEMPLATE, RenderError, output_path
from .parse_check import ResumeParseChecker, extract_text, page_count
from .pdf import PdfTemplate
from .word import DocxTemplate

__all__ = ["ResumeRenderer", "estimate_docx_pages", "sha256_file"]

_LINES_PER_PAGE = 48


class _Writer(Protocol):
    def write(self, resume: TailoredResume, contact: ContactInfo, path: Path) -> None: ...


def sha256_file(path: Path) -> str:
    """Hex SHA-256 of a file (C10 provenance)."""
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def estimate_docx_pages(path: Path) -> int:
    """A DOCX has no fixed pagination; estimate pages from wrapped line count."""
    lines = 0
    for paragraph in extract_text(path).splitlines():
        lines += max(1, -(-len(paragraph) // 95))
    return max(1, -(-lines // _LINES_PER_PAGE))


class ResumeRenderer:
    """Implements :class:`~snoozehire.contracts.resume.Renderer` (C8, C11)."""

    def __init__(
        self,
        *,
        pdf: PdfTemplate | None = None,
        parse_checker: ResumeParseChecker | None = None,
    ) -> None:
        self._pdf = pdf or PdfTemplate()
        self._checker = parse_checker or ResumeParseChecker()

    def _writer(self, fmt: OutputFormat, template: str | None) -> tuple[_Writer, str]:
        if template is None or template == BUILTIN_TEMPLATE:
            writer: _Writer = self._pdf if fmt is OutputFormat.PDF else DocxTemplate()
            return writer, BUILTIN_TEMPLATE
        path = Path(template)
        suffix = path.suffix.lower()
        if suffix == ".docx":
            if fmt is not OutputFormat.DOCX:
                msg = "a DOCX template renders DOCX output; ask for fmt=docx"
                raise RenderError(msg)
            return DocxTemplate(path), path.name
        if suffix == ".tex":
            if fmt is not OutputFormat.PDF:
                msg = "a LaTeX template renders PDF output; ask for fmt=pdf"
                raise RenderError(msg)
            return LatexTemplate(path), path.name
        msg = f"unknown template {path.name!r}: use builtin-ats, a .docx or a .tex file"
        raise RenderError(msg)

    def render(
        self,
        resume: TailoredResume,
        contact: ContactInfo,
        *,
        fmt: OutputFormat,
        out_dir: Path,
        template: str | None = None,
    ) -> ResumeArtifact:
        """Write the file under ``out_dir`` and return its artifact record."""
        writer, template_name = self._writer(fmt, template)
        path = output_path(resume, contact, fmt, out_dir)
        writer.write(resume, contact, path)
        pages = page_count(path) if fmt is OutputFormat.PDF else estimate_docx_pages(path)
        return ResumeArtifact(
            path=str(path),
            sha256=sha256_file(path),
            format=fmt,
            template=template_name,
            page_count=pages,
            parse_check=self.parse_check(path, resume, contact),
        )

    def parse_check(self, path: Path, resume: TailoredResume, contact: ContactInfo) -> ParseCheck:
        """Parse ``path`` back, expecting ``resume``'s headings in order (C8, BF19)."""
        return self._checker.check(
            path,
            expected_contact=contact,
            expected_headings=[s.name for s in resume.sections if s.lines],
        )
