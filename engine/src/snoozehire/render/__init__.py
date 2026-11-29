"""PDF/DOCX rendering and the parse check (C8, C10, C11, BF19).

Owned by the resume module (docs/build/BUILD_BRIEF.md section 4).

* :class:`ResumeRenderer` implements ``Renderer``: the built-in ATS template (PDF and
  DOCX), the member's own DOCX or LaTeX template, SHA-256 and page count for provenance,
  and a parse check of every output.
* :class:`ResumeParseChecker` implements ``ParseChecker`` with open parsers
  (pdfminer.six, python-docx).
* :func:`extract_text` gives the text an ATS sees, so the scorer can score the file.
"""

from .latex import LatexTemplate, find_toolchain, latex_escape
from .layout import BUILTIN_TEMPLATE, RenderError, to_winansi
from .parse_check import ResumeParseChecker, extract_text, page_count
from .pdf import PdfTemplate
from .renderer import ResumeRenderer, sha256_file
from .word import DocxTemplate

__all__ = [
    "BUILTIN_TEMPLATE",
    "DocxTemplate",
    "LatexTemplate",
    "PdfTemplate",
    "RenderError",
    "ResumeParseChecker",
    "ResumeRenderer",
    "extract_text",
    "find_toolchain",
    "latex_escape",
    "page_count",
    "sha256_file",
    "to_winansi",
]
