r"""The member's own LaTeX template (C11).

A template is a ``.tex`` file with these markers: ``<<full_name>>``, ``<<email>>``,
``<<phone>>``, ``<<city>>``, ``<<links>>``, ``<<contact_line>>`` and ``<<sections>>``.
Every value is LaTeX-escaped, so resume text can never inject commands. Sections are
written as ``\section*{...}`` with ``itemize`` lists.

Compiling needs a local TeX toolchain (``tectonic`` or ``pdflatex``); it runs without a
shell, without ``\write18`` (``-no-shell-escape``) and with a timeout. ``snoozehire
doctor`` should report when no toolchain is installed (ON7).
"""

from __future__ import annotations

import shutil
import subprocess
import tempfile
from pathlib import Path

from snoozehire.contracts.resume import ContactInfo, TailoredResume

from .layout import BlockKind, RenderError, contact_line, layout

__all__ = ["MARKERS", "LatexTemplate", "find_toolchain", "latex_escape"]

MARKERS = (
    "<<full_name>>",
    "<<email>>",
    "<<phone>>",
    "<<city>>",
    "<<links>>",
    "<<contact_line>>",
    "<<sections>>",
)

_ESCAPES = {
    "\\": r"\textbackslash{}",
    "{": r"\{",
    "}": r"\}",
    "$": r"\$",
    "&": r"\&",
    "#": r"\#",
    "^": r"\textasciicircum{}",
    "_": r"\_",
    "~": r"\textasciitilde{}",
    "%": r"\%",
    "<": r"\textless{}",
    ">": r"\textgreater{}",
    "|": r"\textbar{}",
}


def latex_escape(text: str) -> str:
    """Escape every LaTeX special character in ``text``."""
    return "".join(_ESCAPES.get(ch, ch) for ch in text)


def find_toolchain() -> list[str] | None:
    """The command prefix of an installed TeX engine, or None."""
    tectonic = shutil.which("tectonic")
    if tectonic:
        return [tectonic, "--keep-logs", "--untrusted"]
    pdflatex = shutil.which("pdflatex")
    if pdflatex:
        return [pdflatex, "-no-shell-escape", "-interaction=nonstopmode", "-halt-on-error"]
    return None


def _sections(resume: TailoredResume) -> str:
    out: list[str] = []
    for section in layout(resume):
        out.append(f"\\section*{{{latex_escape(section.name)}}}")
        in_list = False
        for block in section.blocks:
            text = latex_escape(block.text)
            if block.kind is BlockKind.BULLET:
                if not in_list:
                    out.append(r"\begin{itemize}")
                    in_list = True
                out.append(f"  \\item {text}")
                continue
            if in_list:
                out.append(r"\end{itemize}")
                in_list = False
            out.append(
                f"\\textbf{{{text}}}\\\\" if block.kind is BlockKind.HEADER else f"{text}\\\\"
            )
        if in_list:
            out.append(r"\end{itemize}")
    return "\n".join(out)


class LatexTemplate:
    """Fills a member ``.tex`` template and compiles it to PDF (C11)."""

    def __init__(self, template: Path, *, timeout_s: float = 120.0) -> None:
        if not template.is_file() or template.suffix.lower() != ".tex":
            msg = f"LaTeX template not found or not a .tex file: {template.name}"
            raise RenderError(msg)
        self.template = template
        self.timeout_s = timeout_s

    def source(self, resume: TailoredResume, contact: ContactInfo) -> str:
        """The filled-in LaTeX source."""
        text = self.template.read_text("utf-8")
        if "<<sections>>" not in text:
            msg = "the LaTeX template has no <<sections>> marker"
            raise RenderError(msg)
        values = {
            "<<full_name>>": contact.full_name,
            "<<email>>": str(contact.email),
            "<<phone>>": contact.phone or "",
            "<<city>>": contact.city or "",
            "<<links>>": " | ".join(contact.links[k] for k in sorted(contact.links)),
            "<<contact_line>>": contact_line(contact),
        }
        for marker, value in values.items():
            text = text.replace(marker, latex_escape(value))
        return text.replace("<<sections>>", _sections(resume))

    def write(self, resume: TailoredResume, contact: ContactInfo, path: Path) -> None:
        """Compile the filled template to ``path``."""
        command = find_toolchain()
        if command is None:
            msg = "no LaTeX toolchain found (install tectonic or pdflatex)"
            raise RenderError(msg)
        source = self.source(resume, contact)
        with tempfile.TemporaryDirectory(prefix="snoozehire-tex-") as tmp:
            work = Path(tmp)
            (work / "resume.tex").write_text(source, "utf-8")
            try:
                result = subprocess.run(  # noqa: S603 - fixed argv, no shell
                    [*command, "resume.tex"],
                    cwd=work,
                    capture_output=True,
                    timeout=self.timeout_s,
                    check=False,
                )
            except subprocess.TimeoutExpired as exc:
                msg = f"LaTeX compile timed out after {self.timeout_s:g}s"
                raise RenderError(msg) from exc
            output = work / "resume.pdf"
            if result.returncode != 0 or not output.is_file():
                tail = result.stdout.decode("utf-8", "replace")[-400:]
                msg = f"LaTeX compile failed: {tail}"
                raise RenderError(msg)
            shutil.copyfile(output, path)
