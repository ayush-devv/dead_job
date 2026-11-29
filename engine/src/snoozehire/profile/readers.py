"""Turn a resume file into numbered source lines (ON2).

Each reader returns :class:`SourceLine` objects carrying a locator (``p1:l14`` for a
PDF, ``para12`` for DOCX, ``l14`` for text formats) and layout hints (heading, bullet),
so every fact can point back to where it came from. The parser in
:mod:`snoozehire.profile.importer` is the same for every format.

LaTeX: the common ``\\resumeSubheading``-style macros (as in widely used one-page
templates) are expanded into one "Title, Company | Dates" line; other markup is turned
into text with pylatexenc.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

from docx import Document
from pdfminer.high_level import extract_text as pdfminer_text
from pylatexenc.latex2text import LatexNodes2Text

from snoozehire.contracts.resume import ImportFormat

__all__ = [
    "SourceLine",
    "detect_format",
    "docx_lines",
    "latex_lines",
    "markdown_lines",
    "pdf_lines",
    "read_lines",
    "text_lines",
]

_BULLET = re.compile(r"^\s*(?:[-*+\u2022\u25aa\u25cf\u2013\u00b7]|\d{1,2}[.)])\s+")


@dataclass(frozen=True, slots=True)
class SourceLine:
    """One line of the member's resume, with where it is and how it looked."""

    text: str
    locator: str
    heading: bool = False
    bullet: bool = False


_FORMATS = {
    ".pdf": ImportFormat.PDF,
    ".docx": ImportFormat.DOCX,
    ".tex": ImportFormat.LATEX,
    ".md": ImportFormat.MARKDOWN,
    ".markdown": ImportFormat.MARKDOWN,
    ".txt": ImportFormat.TEXT,
}


def detect_format(path: Path) -> ImportFormat:
    """The import format implied by the file extension."""
    try:
        return _FORMATS[path.suffix.lower()]
    except KeyError:
        msg = (
            f"unsupported resume format {path.suffix or '(none)'}: use PDF, DOCX, LaTeX or Markdown"
        )
        raise ValueError(msg) from None


def _plain(text: str, locator: str, *, heading: bool = False) -> SourceLine | None:
    bullet = _BULLET.match(text) is not None
    clean = _BULLET.sub("", text).strip() if bullet else text.strip()
    if not clean:
        return None
    return SourceLine(clean, locator, heading=heading, bullet=bullet)


def text_lines(text: str) -> list[SourceLine]:
    """Plain text: one source line per non-empty line."""
    out: list[SourceLine] = []
    for number, raw in enumerate(text.splitlines(), start=1):
        line = _plain(raw, f"l{number}")
        if line is not None:
            out.append(line)
    return out


_MD_INLINE = (
    (re.compile(r"!\[[^\]]*\]\([^)]*\)"), ""),
    (re.compile(r"\[([^\]]+)\]\(([^)]+)\)"), r"\1 (\2)"),
    (re.compile(r"(\*\*|__)(.+?)\1"), r"\2"),
    (re.compile(r"(?<![*\w])[*_](.+?)[*_](?![*\w])"), r"\1"),
    (re.compile(r"`([^`]*)`"), r"\1"),
)


def markdown_lines(text: str) -> list[SourceLine]:
    """Markdown: ``#`` headings and ``-``/``*``/``1.`` bullets; inline markup removed."""
    out: list[SourceLine] = []
    for number, raw in enumerate(text.splitlines(), start=1):
        stripped = raw.strip()
        if not stripped or re.fullmatch(r"[-=*_]{3,}", stripped):
            continue
        heading = stripped.startswith("#")
        body = stripped.lstrip("#").strip() if heading else raw
        for pattern, repl in _MD_INLINE:
            body = pattern.sub(repl, body)
        line = _plain(body, f"l{number}", heading=heading)
        if line is not None:
            out.append(line)
    return out


def pdf_lines(path: Path) -> list[SourceLine]:
    """PDF text via pdfminer.six, page by page."""
    out: list[SourceLine] = []
    for page, page_text in enumerate(pdfminer_text(str(path)).split("\f"), start=1):
        for number, raw in enumerate(page_text.splitlines(), start=1):
            line = _plain(raw, f"p{page}:l{number}")
            if line is not None:
                out.append(line)
    return out


def docx_lines(path: Path) -> list[SourceLine]:
    """DOCX paragraphs; ``Heading``/``Title`` styles are headings, ``List`` styles bullets."""
    doc = Document(str(path))
    out: list[SourceLine] = []
    for number, paragraph in enumerate(doc.paragraphs, start=1):
        style = paragraph.style.name if paragraph.style is not None else ""
        style = style or ""
        heading = style.startswith("Heading")
        line = _plain(paragraph.text, f"para{number}", heading=heading)
        if line is None:
            continue
        if style.startswith("List") and not line.bullet:
            line = SourceLine(line.text, line.locator, heading=line.heading, bullet=True)
        out.append(line)
    for t_index, table in enumerate(doc.tables, start=1):
        for r_index, row in enumerate(table.rows, start=1):
            for c_index, cell in enumerate(row.cells, start=1):
                line = _plain(cell.text, f"table{t_index}:r{r_index}c{c_index}")
                if line is not None:
                    out.append(line)
    return out


# --------------------------------------------------------------------------- LaTeX


def _brace_args(text: str, start: int, count: int) -> tuple[list[str], int] | None:
    """Read ``count`` balanced ``{...}`` arguments starting at ``start``."""
    args: list[str] = []
    i = start
    for _ in range(count):
        while i < len(text) and text[i] in " \t\r\n":
            i += 1
        if i >= len(text) or text[i] != "{":
            return None
        depth = 0
        j = i
        while j < len(text):
            if text[j] == "\\":
                j += 2
                continue
            if text[j] == "{":
                depth += 1
            elif text[j] == "}":
                depth -= 1
                if depth == 0:
                    break
            j += 1
        if depth != 0:
            return None
        args.append(text[i + 1 : j])
        i = j + 1
    return args, i


_TEX = LatexNodes2Text(math_mode="text", strict_latex_spaces=True)


def _tex_text(fragment: str) -> str:
    fragment = re.sub(r"\\href\{[^}]*\}\{", "{", fragment)
    text = str(_TEX.latex_to_text(fragment))  # pyright: ignore[reportUnknownMemberType, reportUnknownArgumentType]
    return re.sub(r"\s+", " ", text).strip()


_MACROS: dict[str, tuple[int, str]] = {
    # name: (argument count, how to join them); {0}.. are argument positions.
    "resumeSubheading": (4, "{2}, {0} | {3}"),
    "resumeSubSubheading": (2, "{0} | {1}"),
    "resumeProjectHeading": (2, "{0} | {1}"),
    "resumeItem": (1, "\u2022 {0}"),
    "section": (1, "\n#{0}\n"),
    "section*": (1, "\n#{0}\n"),
    "subsection": (1, "\n#{0}\n"),
    "item": (0, "\n\u2022 "),
}
_MACRO = re.compile(
    r"\\(resumeSubheading|resumeSubSubheading|resumeProjectHeading|resumeItem|section\*?|subsection|item)\b"
)
_COMMENT = re.compile(r"(?<!\\)%.*")


def latex_lines(source: str) -> list[SourceLine]:
    """LaTeX: the document body with resume macros expanded, then converted to text."""
    body = source
    if "\\begin{document}" in body:
        body = body.split("\\begin{document}", 1)[1]
    body = body.split("\\end{document}", 1)[0]
    body = "\n".join(_COMMENT.sub("", ln) for ln in body.splitlines())
    pieces: list[str] = []
    i = 0
    for match in _MACRO.finditer(body):
        if match.start() < i:
            continue
        pieces.append(body[i : match.start()])
        count, pattern = _MACROS[match.group(1)]
        no_args: tuple[list[str], int] = ([], match.end())
        parsed = _brace_args(body, match.end(), count) if count else no_args
        if parsed is None:
            i = match.end()
            continue
        args, i = parsed
        texts = [_tex_text(a) for a in args]
        pieces.append("\n" + pattern.format(*texts) + "\n")
    pieces.append(body[i:])
    expanded = "".join(pieces)
    out: list[SourceLine] = []
    for number, raw in enumerate(expanded.splitlines(), start=1):
        heading = raw.strip().startswith("#")
        text = raw.strip().lstrip("#") if heading else raw
        if not heading and "\\" in text:
            text = _tex_text(text)
        elif heading:
            text = text.strip()
        line = _plain(text, f"l{number}", heading=heading)
        if line is not None and any(ch.isalnum() for ch in line.text):
            out.append(line)
    return out


def read_lines(
    path: Path, fmt: ImportFormat | None = None
) -> tuple[ImportFormat, list[SourceLine]]:
    """Read ``path`` (format from the extension unless given) into source lines."""
    fmt = fmt or detect_format(path)
    if fmt is ImportFormat.PDF:
        return fmt, pdf_lines(path)
    if fmt is ImportFormat.DOCX:
        return fmt, docx_lines(path)
    text = path.read_text("utf-8")
    if fmt is ImportFormat.LATEX:
        return fmt, latex_lines(text)
    if fmt is ImportFormat.MARKDOWN:
        return fmt, markdown_lines(text)
    if fmt is ImportFormat.TEXT:
        return fmt, text_lines(text)
    msg = f"cannot read format {fmt.value}"
    raise ValueError(msg)
