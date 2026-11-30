# pyright: reportUnknownMemberType=false
# (reportlab canvas stubs leave coordinate parameters untyped)
"""Rendering (C8, C10, C11) and the parse check (BF19)."""

from __future__ import annotations

from pathlib import Path

import pytest
from docx import Document
from reportlab.pdfgen import canvas

from snoozehire.contracts.resume import (
    ContactInfo,
    OutputFormat,
    ParseChecker,
    Renderer,
    TailoredResume,
)
from snoozehire.render import (
    BUILTIN_TEMPLATE,
    LatexTemplate,
    RenderError,
    ResumeParseChecker,
    ResumeRenderer,
    extract_text,
    find_toolchain,
    latex_escape,
    sha256_file,
    to_winansi,
)
from snoozehire.scoring import DeterministicAtsScorer

from .conftest import line, resume_from, rich_bank


@pytest.fixture
def renderer() -> ResumeRenderer:
    return ResumeRenderer()


def test_protocols(renderer: ResumeRenderer) -> None:
    assert isinstance(renderer, Renderer)
    assert isinstance(ResumeParseChecker(), ParseChecker)


def test_builtin_pdf_is_parseable_and_hashed(
    renderer: ResumeRenderer, good_resume: TailoredResume, asha_contact: ContactInfo, tmp_path: Path
) -> None:
    artifact = renderer.render(good_resume, asha_contact, fmt=OutputFormat.PDF, out_dir=tmp_path)
    path = Path(artifact.path)
    assert path.parent == tmp_path.resolve()
    assert path.name == "asha-test-master-r1.pdf"
    assert artifact.template == BUILTIN_TEMPLATE
    assert artifact.page_count == 1
    assert artifact.sha256 == sha256_file(path)
    check = artifact.parse_check
    assert check is not None
    assert check.passed, check.issues
    assert check.headings_found == ["summary", "experience", "education", "skills"]
    text = extract_text(path)
    assert "Built a FastAPI service that handles 2,000 requests per second" in text
    assert "asha.test@example.com" in text


def test_pdf_rendering_is_reproducible(
    renderer: ResumeRenderer, good_resume: TailoredResume, asha_contact: ContactInfo, tmp_path: Path
) -> None:
    first = renderer.render(good_resume, asha_contact, fmt=OutputFormat.PDF, out_dir=tmp_path / "a")
    second = renderer.render(
        good_resume, asha_contact, fmt=OutputFormat.PDF, out_dir=tmp_path / "b"
    )
    assert first.sha256 == second.sha256


def test_rendered_pdf_scores_like_its_text(
    renderer: ResumeRenderer, good_resume: TailoredResume, asha_contact: ContactInfo, tmp_path: Path
) -> None:
    from snoozehire.contracts.resume import JdExtraction

    from .conftest import rich_bank as bank_factory

    jd = JdExtraction(
        title="Backend Engineer", company="Acme", required_skills=["Python", "FastAPI", "Redis"]
    )
    artifact = renderer.render(good_resume, asha_contact, fmt=OutputFormat.PDF, out_dir=tmp_path)
    scorer = DeterministicAtsScorer(reference_year=2026)
    from_file = scorer.score(extract_text(Path(artifact.path)), jd, bank_factory())
    assert from_file.parse_ok
    assert set(from_file.matched_keywords) == {"Python", "FastAPI", "Redis"}


def test_builtin_docx(
    renderer: ResumeRenderer, good_resume: TailoredResume, asha_contact: ContactInfo, tmp_path: Path
) -> None:
    artifact = renderer.render(good_resume, asha_contact, fmt=OutputFormat.DOCX, out_dir=tmp_path)
    assert artifact.format is OutputFormat.DOCX
    assert artifact.path.endswith(".docx")
    assert artifact.page_count == 1
    assert artifact.parse_check is not None
    assert artifact.parse_check.passed, artifact.parse_check.issues
    doc = Document(artifact.path)
    styles = {p.style.name for p in doc.paragraphs if p.style is not None}
    assert "List Bullet" in styles


def test_member_docx_template(
    renderer: ResumeRenderer, good_resume: TailoredResume, asha_contact: ContactInfo, tmp_path: Path
) -> None:
    template = tmp_path / "mine.docx"
    doc = Document()
    doc.add_paragraph("{{full_name}}")
    doc.add_paragraph("Reach me: {{contact_line}}")
    doc.add_paragraph("{{sections}}")
    doc.add_paragraph("References on request")
    doc.save(str(template))
    artifact = renderer.render(
        good_resume,
        asha_contact,
        fmt=OutputFormat.DOCX,
        out_dir=tmp_path / "out",
        template=str(template),
    )
    assert artifact.template == "mine.docx"
    text = extract_text(Path(artifact.path))
    assert text.startswith("Asha Test\nReach me: asha.test@example.com")
    assert "{{" not in text
    assert text.index("Experience") < text.index("References on request")
    assert artifact.parse_check is not None
    assert artifact.parse_check.passed, artifact.parse_check.issues


def test_docx_template_without_sections_slot(
    renderer: ResumeRenderer, good_resume: TailoredResume, asha_contact: ContactInfo, tmp_path: Path
) -> None:
    template = tmp_path / "bad.docx"
    doc = Document()
    doc.add_paragraph("{{full_name}}")
    doc.save(str(template))
    with pytest.raises(RenderError, match="sections"):
        renderer.render(
            good_resume,
            asha_contact,
            fmt=OutputFormat.DOCX,
            out_dir=tmp_path,
            template=str(template),
        )


@pytest.mark.parametrize(
    ("fmt", "suffix"),
    [(OutputFormat.PDF, ".docx"), (OutputFormat.DOCX, ".tex"), (OutputFormat.PDF, ".odt")],
)
def test_template_format_mismatch(
    renderer: ResumeRenderer,
    good_resume: TailoredResume,
    asha_contact: ContactInfo,
    tmp_path: Path,
    fmt: OutputFormat,
    suffix: str,
) -> None:
    template = tmp_path / f"t{suffix}"
    template.write_bytes(b"x")
    with pytest.raises(RenderError):
        renderer.render(
            good_resume, asha_contact, fmt=fmt, out_dir=tmp_path, template=str(template)
        )


def test_latex_source_escapes_everything(
    good_resume: TailoredResume, asha_contact: ContactInfo, tmp_path: Path
) -> None:
    template = tmp_path / "t.tex"
    template.write_text(
        "\\documentclass{article}\\begin{document}<<full_name>> -- <<contact_line>>\n<<sections>>\\end{document}",
        "utf-8",
    )
    hostile = resume_from(
        {"Experience": [line("Cut latency 40% \\input{/etc/passwd} $x$ & {more}", "bullet-2")]}
    )
    source = LatexTemplate(template).source(hostile, asha_contact)
    assert "\\input{" not in source
    assert "40\\%" in source
    assert "\\textbackslash{}input\\{/etc/passwd\\}" in source
    assert "\\section*{Experience}" in source
    assert "\\begin{itemize}" in source
    good = LatexTemplate(template).source(good_resume, asha_contact)
    assert "\\textbf{Software Engineer, Example Corp \\textbar{} Jul 2022 - Present}" in good


def test_latex_escape() -> None:
    assert latex_escape("a_b#c~d^e") == "a\\_b\\#c\\textasciitilde{}d\\textasciicircum{}e"


def test_latex_template_requires_sections_marker(asha_contact: ContactInfo, tmp_path: Path) -> None:
    template = tmp_path / "t.tex"
    template.write_text("no marker", "utf-8")
    with pytest.raises(RenderError, match="sections"):
        LatexTemplate(template).source(resume_from({}), asha_contact)


@pytest.mark.live
def test_latex_compiles_when_a_toolchain_is_installed(
    renderer: ResumeRenderer, good_resume: TailoredResume, asha_contact: ContactInfo, tmp_path: Path
) -> None:
    if find_toolchain() is None:
        pytest.skip("no tectonic or pdflatex on PATH")
    template = tmp_path / "t.tex"
    template.write_text(
        "\\documentclass{article}\\begin{document}<<full_name>>\\\\<<contact_line>>\n<<sections>>\\end{document}",
        "utf-8",
    )
    artifact = renderer.render(
        good_resume, asha_contact, fmt=OutputFormat.PDF, out_dir=tmp_path, template=str(template)
    )
    assert artifact.parse_check is not None
    assert artifact.parse_check.extractable


def test_to_winansi_maps_or_refuses() -> None:
    assert to_winansi("\u2265 3 years \u2192 lead") == ">= 3 years -> lead"
    assert to_winansi("Zo\u00eb \u2013 caf\u00e9") == "Zo\u00eb \u2013 caf\u00e9"
    with pytest.raises(RenderError, match="U\\+0905"):
        to_winansi("\u0905\u0936\u093e")


def test_to_winansi_spells_out_symbols_seen_on_real_resumes() -> None:
    # A real resume's "(\u223c15 hours/week saved)" parked the first live application.
    assert to_winansi("(\u223c15 hours/week saved)") == "(~15 hours/week saved)"
    assert to_winansi("\u20b915 LPA") == "Rs.15 LPA"
    assert to_winansi("\u2605 4.8 \u25cf Java \u25aa Kafka") == "* 4.8 \u2022 Java \u2022 Kafka"
    assert to_winansi("1\u20442 \u2219 3\u22154") == "1/2 \u00b7 3/4"
    for mapped in ("~", "Rs.", "*", "\u2022", "\u00b7", "/"):
        mapped.encode("cp1252")  # every replacement is itself in the standard fonts


def test_unicode_name_without_font_fails_loudly(
    renderer: ResumeRenderer, good_resume: TailoredResume, tmp_path: Path
) -> None:
    contact = ContactInfo(full_name="\u0906\u0936\u093e Test", email="asha.test@example.com")
    with pytest.raises(RenderError):
        renderer.render(good_resume, contact, fmt=OutputFormat.PDF, out_dir=tmp_path)


def test_output_name_is_safe(
    renderer: ResumeRenderer, asha_contact: ContactInfo, tmp_path: Path
) -> None:
    resume = resume_from({"Skills": [line("Python", "skill-python")]}).model_copy(
        update={"opportunity_id": "li:../../etc"}
    )
    artifact = renderer.render(resume, asha_contact, fmt=OutputFormat.PDF, out_dir=tmp_path)
    assert Path(artifact.path).parent == tmp_path.resolve()
    assert ":" not in Path(artifact.path).name


# --------------------------------------------------------------------------- parse check


def _image_only_pdf(path: Path) -> None:
    c = canvas.Canvas(str(path))
    c.rect(50, 50, 400, 600, fill=1)
    c.save()


def test_parse_check_flags_pdf_without_text(tmp_path: Path, asha_contact: ContactInfo) -> None:
    path = tmp_path / "scan.pdf"
    _image_only_pdf(path)
    check = ResumeParseChecker().check(path, expected_contact=asha_contact)
    assert not check.extractable
    assert not check.contact_found
    assert not check.passed


def test_parse_check_flags_two_column_order(tmp_path: Path, asha_contact: ContactInfo) -> None:
    path = tmp_path / "columns.pdf"
    c = canvas.Canvas(str(path))
    c.setFont("Helvetica", 10)
    c.drawString(40, 800, "Asha Test")
    c.drawString(40, 785, "asha.test@example.com | +1-555-0100")
    # A sidebar (Skills, Education) on the left and Experience on the right: a parser
    # reads the sidebar first, so the intended order (Experience first) is lost.
    sidebar = ["Skills", "Python, FastAPI", "Education", "B.Tech, Example University"]
    main = ["Experience", *[f"Built service number {i} with Python and FastAPI" for i in range(8)]]
    for i, text in enumerate(sidebar):
        c.drawString(40, 750 - 14 * i, text)
    for i, text in enumerate(main):
        c.drawString(250, 750 - 14 * i, text)
    c.save()
    check = ResumeParseChecker().check(
        path, expected_contact=asha_contact, expected_headings=["Experience", "Skills", "Education"]
    )
    assert check.contact_found
    assert not check.reading_order_ok


def test_parse_check_reports_missing_contact_and_phone(tmp_path: Path) -> None:
    path = tmp_path / "plain.md"
    path.write_text(
        "Experience\n" + "Built things with Python. " * 10 + "\nEducation\nSkills\n", "utf-8"
    )
    check = ResumeParseChecker().check(path)
    assert not check.contact_found
    assert "no email address found" in check.issues
    expected = ContactInfo(
        full_name="Asha Test", email="asha.test@example.com", phone="+1-555-0100"
    )
    check2 = ResumeParseChecker().check(path, expected_contact=expected)
    assert "the phone number cannot be read back" in check2.issues


def test_parse_check_duplicate_heading_and_ligature(tmp_path: Path) -> None:
    path = tmp_path / "dup.txt"
    path.write_text(
        "Asha Test\nasha.test@example.com\nExperience\n"
        + "E\ufb03cient services. " * 10
        + "\nExperience\n",
        "utf-8",
    )
    check = ResumeParseChecker().check(path)
    assert not check.reading_order_ok
    assert any("ligature" in issue for issue in check.issues)


def test_parse_check_unreadable_file_is_a_finding(tmp_path: Path) -> None:
    path = tmp_path / "broken.pdf"
    path.write_bytes(b"%PDF-1.4 not really")
    check = ResumeParseChecker().check(path)
    assert not check.passed
    assert check.issues[0].startswith("could not parse the file")


def test_extract_text_refuses_unknown_types(tmp_path: Path) -> None:
    path = tmp_path / "x.odt"
    path.write_bytes(b"x")
    with pytest.raises(RenderError):
        extract_text(path)


def test_master_bank_round_trips_through_render(
    renderer: ResumeRenderer, asha_contact: ContactInfo, tmp_path: Path
) -> None:
    from snoozehire.tailoring import FactBankTailorer, master_request

    resume = FactBankTailorer().build(master_request(rich_bank()))
    artifact = renderer.render(resume, asha_contact, fmt=OutputFormat.PDF, out_dir=tmp_path)
    assert artifact.parse_check is not None
    assert artifact.parse_check.passed, artifact.parse_check.issues
