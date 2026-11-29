"""The built-in ATS-friendly PDF template (C8, C11).

Single column, real text (no images), standard PDF fonts (Helvetica), plain section
headings, bullets as text and dates on the entry line. Rendering is reproducible:
reportlab's invariant mode keeps timestamps and IDs out of the file, so the same resume
always gives the same bytes and the same SHA-256 (C10 provenance).

The standard fonts cover the WinAnsi set only. For names or text outside it, pass a
TrueType font (``font_path``); otherwise rendering fails loudly rather than dropping a
character (see :func:`~snoozehire.render.layout.to_winansi`).
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from xml.sax.saxutils import escape

from reportlab.lib.enums import TA_CENTER
from reportlab.lib.pagesizes import A4, LETTER
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib.units import mm
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.platypus import Flowable, HRFlowable, Paragraph, SimpleDocTemplate, Spacer

from snoozehire.contracts.resume import ContactInfo, TailoredResume

from .layout import BlockKind, RenderError, contact_line, layout, to_winansi

__all__ = ["PdfTemplate"]

_LETTER_COUNTRIES = frozenset({"US", "CA"})


class PdfTemplate:
    """Writes a :class:`TailoredResume` as a one-column PDF with a real text layer."""

    def __init__(
        self,
        *,
        font_path: Path | None = None,
        bold_font_path: Path | None = None,
        base_size: float = 10.0,
    ) -> None:
        self.base_size = base_size
        self._regular = "Helvetica"
        self._bold = "Helvetica-Bold"
        self._unicode = font_path is not None
        if font_path is not None:
            self._regular = self._register("SnoozeHireSans", font_path)
            self._bold = self._register("SnoozeHireSans-Bold", bold_font_path or font_path)

    @staticmethod
    def _register(name: str, path: Path) -> str:
        if not path.is_file():
            msg = f"font file not found: {path.name}"
            raise RenderError(msg)
        pdfmetrics.registerFont(TTFont(name, str(path)))  # pyright: ignore[reportUnknownMemberType]
        return name

    def _text(self, value: str) -> str:
        clean = value if self._unicode else to_winansi(value)
        return escape(clean)

    def _styles(self) -> dict[str, ParagraphStyle]:
        size = self.base_size
        return {
            "name": ParagraphStyle(
                "name",
                fontName=self._bold,
                fontSize=size + 6,
                leading=size + 9,
                alignment=TA_CENTER,
            ),
            "contact": ParagraphStyle(
                "contact",
                fontName=self._regular,
                fontSize=size - 1,
                leading=size + 2,
                alignment=TA_CENTER,
            ),
            "heading": ParagraphStyle(
                "heading",
                fontName=self._bold,
                fontSize=size + 1.5,
                leading=size + 4,
                spaceBefore=7,
                spaceAfter=1,
            ),
            "header": ParagraphStyle(
                "header", fontName=self._bold, fontSize=size, leading=size + 3, spaceBefore=3
            ),
            "bullet": ParagraphStyle(
                "bullet",
                fontName=self._regular,
                fontSize=size,
                leading=size + 2.6,
                leftIndent=11,
                bulletIndent=2,
            ),
            "paragraph": ParagraphStyle(
                "paragraph", fontName=self._regular, fontSize=size, leading=size + 2.6, spaceAfter=1
            ),
        }

    def write(self, resume: TailoredResume, contact: ContactInfo, path: Path) -> None:
        """Render ``resume`` to ``path``."""
        styles = self._styles()
        story: list[Flowable] = [
            Paragraph(self._text(contact.full_name), styles["name"]),
            Paragraph(self._text(contact_line(contact)), styles["contact"]),
            Spacer(1, 2 * mm),
        ]
        add: Callable[[Flowable], None] = story.append
        for section in layout(resume):
            add(Paragraph(self._text(section.name), styles["heading"]))
            add(HRFlowable(width="100%", thickness=0.6, spaceBefore=0, spaceAfter=2))
            for block in section.blocks:
                text = self._text(block.text)
                if block.kind is BlockKind.BULLET:
                    add(Paragraph(text, styles["bullet"], bulletText="-"))
                else:
                    add(Paragraph(text, styles[block.kind.value]))
        page = LETTER if (contact.country or "") in _LETTER_COUNTRIES else A4
        doc = SimpleDocTemplate(
            str(path),
            pagesize=page,
            leftMargin=15 * mm,
            rightMargin=15 * mm,
            topMargin=12 * mm,
            bottomMargin=12 * mm,
            title=f"{contact.full_name} - Resume",
            author=contact.full_name,
            creator="SnoozeHire",
            invariant=1,
        )
        doc.build(story)
