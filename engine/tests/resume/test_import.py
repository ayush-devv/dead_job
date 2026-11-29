"""Resume import into the fact bank (ON1, ON2, ON9) for every format, with round trips."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest
from docx import Document

from snoozehire.contracts.resume import ContactInfo, FactBank, FactKind, ImportFormat, OutputFormat
from snoozehire.profile import ImportResult, ResumeImporter, import_resume
from snoozehire.profile.readers import detect_format, latex_lines, markdown_lines, text_lines
from snoozehire.render import ResumeRenderer
from snoozehire.tailoring import FactBankTailorer, MachineFabricationChecker, master_request

from .conftest import FIXTURES, TODAY, rich_bank

NOW = datetime(2026, 11, 29, tzinfo=UTC)


def importer() -> ResumeImporter:
    return ResumeImporter(reference_date=NOW)


def by_kind(bank: FactBank, kind: FactKind) -> list[str]:
    return [i.text for i in bank.items if i.kind is kind]


def test_markdown_import(fixtures_dir: Path) -> None:
    result = importer().import_file(fixtures_dir / "asha_test_resume.md", member_id="asha")
    bank = result.fact_bank
    assert result.contact == ContactInfo(
        full_name="Asha Test",
        email="asha.test@example.com",
        phone="+1-555-0100",
        links={
            "github": "https://github.com/asha-test",
            "portfolio": "https://example.com/asha-test",
        },
    )
    assert by_kind(bank, FactKind.ROLE) == [
        "Software Engineer, Example Corp",
        "Software Engineering Intern, Sample Labs",
    ]
    role = bank.get("role-1")
    assert role is not None
    assert (role.start, role.end, role.locked) == ("2022-07", "present", True)
    bullet = bank.get("bullet-1")
    assert bullet is not None
    assert bullet.parent_id == "role-1"
    assert bullet.text == "Built a FastAPI service handling 2,000 requests per second"
    assert bullet.skills == ["FastAPI"]
    assert bullet.source.file_name == "asha_test_resume.md"
    assert bullet.source.format is ImportFormat.MARKDOWN
    assert bullet.source.locator.startswith("l")
    assert bullet.source.excerpt == bullet.text
    python = bank.get("skill-python")
    assert python is not None
    assert python.years == 4.0
    fastapi = bank.get("skill-fastapi")
    assert fastapi is not None
    assert fastapi.years == 2.5
    assert {
        "Python",
        "SQL",
        "Go",
        "FastAPI",
        "Django",
        "PostgreSQL",
        "Redis",
        "Docker",
        "AWS",
        "Git",
    } == set(by_kind(bank, FactKind.SKILL))
    education = bank.get("education-1")
    assert education is not None
    assert (education.text, education.start, education.end) == (
        "B.Tech in Computer Science, Example University",
        "2017",
        "2021",
    )
    project = bank.get("project-1")
    assert project is not None
    assert project.text == "Rate limiter library"
    assert project.skills == ["Python", "Redis"]
    assert by_kind(bank, FactKind.CERTIFICATION) == ["AWS Certified Developer - Associate, 2023"]
    assert by_kind(bank, FactKind.AWARD) == ["Winner, Example Hackathon 2022"]
    assert by_kind(bank, FactKind.SUMMARY) == [
        "Backend engineer focused on Python APIs and reliable data stores."
    ]
    assert by_kind(bank, FactKind.LINK) == [
        "https://github.com/asha-test",
        "https://example.com/asha-test",
    ]
    assert [u.text for u in result.unplaced] == ["Pune, India"]
    assert result.warnings == []


def test_contact_details_stay_out_of_the_fact_bank(fixtures_dir: Path) -> None:
    result = import_resume(fixtures_dir / "asha_test_resume.md", member_id="asha")
    texts = " ".join(i.text + " " + i.source.excerpt for i in result.fact_bank.items)
    assert "asha.test@example.com" not in texts
    assert "555-0100" not in texts


def test_suggested_years_are_not_facts(fixtures_dir: Path) -> None:
    result = importer().import_file(fixtures_dir / "asha_test_resume.md", member_id="asha")
    assert result.suggested_years["FastAPI"] == 4.5
    docker = result.fact_bank.get("skill-docker")
    assert docker is not None
    assert docker.years is None


def test_latex_import(fixtures_dir: Path) -> None:
    result = importer().import_file(fixtures_dir / "asha_test_resume.tex", member_id="asha")
    bank = result.fact_bank
    assert result.contact is not None
    assert result.contact.full_name == "Asha Test"
    assert result.contact.email == "asha.test@example.com"
    assert by_kind(bank, FactKind.ROLE) == [
        "Software Engineer, Example Corp",
        "Software Engineering Intern, Sample Labs",
    ]
    assert "Cut PostgreSQL query latency by 40% with better indexes" in by_kind(
        bank, FactKind.BULLET
    )
    project = bank.get("project-1")
    assert project is not None
    assert (project.text, project.skills, project.start) == (
        "Rate limiter library",
        ["Python", "Redis"],
        "2023",
    )
    assert set(by_kind(bank, FactKind.SKILL)) == {
        "Python",
        "SQL",
        "Go",
        "PostgreSQL",
        "Redis",
        "Docker",
    }
    assert bank.get("skill-x") is None
    assert all(i.source.format is ImportFormat.LATEX for i in bank.items)


def _asha_docx(path: Path) -> None:
    doc = Document()
    doc.add_paragraph("Asha Test")
    doc.add_paragraph("asha.test@example.com | +1-555-0100 | https://github.com/asha-test")
    doc.add_heading("Experience", level=2)
    doc.add_paragraph("Software Engineer, Example Corp | Jul 2022 - Present")
    doc.add_paragraph(
        "Built a FastAPI service handling 2,000 requests per second", style="List Bullet"
    )
    doc.add_paragraph(
        "Cut PostgreSQL query latency by 40% with better indexes", style="List Bullet"
    )
    doc.add_heading("Education", level=2)
    doc.add_paragraph("B.Tech in Computer Science, Example University | 2017 - 2021")
    doc.add_heading("Skills", level=2)
    doc.add_paragraph("Python, FastAPI, PostgreSQL")
    doc.save(str(path))


def test_docx_import(tmp_path: Path) -> None:
    path = tmp_path / "asha.docx"
    _asha_docx(path)
    result = importer().import_file(path, member_id="asha")
    bank = result.fact_bank
    assert result.contact is not None
    assert result.contact.links == {"github": "https://github.com/asha-test"}
    assert by_kind(bank, FactKind.ROLE) == ["Software Engineer, Example Corp"]
    assert len(by_kind(bank, FactKind.BULLET)) == 2
    bullet = bank.get("bullet-1")
    assert bullet is not None
    assert bullet.source.locator.startswith("para")
    assert set(by_kind(bank, FactKind.SKILL)) == {"Python", "FastAPI", "PostgreSQL"}


def test_pdf_round_trip_through_our_renderer(tmp_path: Path, asha_contact: ContactInfo) -> None:
    """Render Asha's master resume, import the PDF back, and get the same facts."""
    original = rich_bank()
    master = FactBankTailorer().build(master_request(original))
    artifact = ResumeRenderer().render(master, asha_contact, fmt=OutputFormat.PDF, out_dir=tmp_path)
    result = importer().import_file(Path(artifact.path), member_id="asha")
    bank = result.fact_bank
    assert result.contact is not None
    assert result.contact.email == "asha.test@example.com"
    assert by_kind(bank, FactKind.ROLE) == by_kind(original, FactKind.ROLE)
    assert sorted(by_kind(bank, FactKind.BULLET)) == sorted(by_kind(original, FactKind.BULLET))
    assert set(by_kind(bank, FactKind.SKILL)) == set(by_kind(original, FactKind.SKILL))
    assert by_kind(bank, FactKind.EDUCATION) == by_kind(original, FactKind.EDUCATION)
    roles = [(i.start, i.end) for i in bank.items if i.kind is FactKind.ROLE]
    assert roles == [("2022-07", "present"), ("2021-01", "2021-06")]
    assert all(
        i.source.format is ImportFormat.PDF and i.source.locator.startswith("p1:")
        for i in bank.items
    )
    # The imported bank is a valid basis for tailoring: its own master passes the check.
    rebuilt = FactBankTailorer().build(master_request(bank))
    assert MachineFabricationChecker(reference_date=TODAY).check(rebuilt, bank).passed


def test_wrapped_pdf_lines_join_their_bullet() -> None:
    lines = text_lines(
        "Experience\nSoftware Engineer, Example Corp | Jul 2022 - Present\n"
        "- Built a FastAPI service handling 2,000 requests per second for the payments\n"
        "team across three regions\n- Cut latency by 40%\n"
    )
    result = importer().parse(lines, member_id="asha", file_name="r.txt", fmt=ImportFormat.TEXT)
    bullets = by_kind(result.fact_bank, FactKind.BULLET)
    assert bullets == [
        "Built a FastAPI service handling 2,000 requests per second for the payments team across three regions",
        "Cut latency by 40%",
    ]
    first = result.fact_bank.get("bullet-1")
    assert first is not None
    assert first.source.locator == "l3-l4"


def test_two_line_role_header() -> None:
    lines = text_lines(
        "Experience\nExample Corp\nSoftware Engineer | 2020 - 2022\n- Built APIs in Python\n"
    )
    result = importer().parse(lines, member_id="asha", file_name="r.txt", fmt=ImportFormat.TEXT)
    role = result.fact_bank.get("role-1")
    assert role is not None
    assert (role.text, role.start, role.end) == ("Software Engineer, Example Corp", "2020", "2022")


def test_lines_before_any_entry_are_unplaced() -> None:
    lines = text_lines("Asha Test\nasha.test@example.com\nExperience\nI like building things\n")
    result = importer().parse(lines, member_id="asha", file_name="r.txt", fmt=ImportFormat.TEXT)
    assert [u.text for u in result.unplaced] == ["I like building things"]


def test_missing_contact_is_a_warning() -> None:
    result = importer().parse(
        text_lines("Skills\nPython\n"), member_id="asha", file_name="r.txt", fmt=ImportFormat.TEXT
    )
    assert result.contact is None
    assert any("name or email" in w for w in result.warnings)
    empty = importer().parse([], member_id="asha", file_name="r.txt", fmt=ImportFormat.TEXT)
    assert any("no facts" in w for w in empty.warnings)


def test_skill_ids_are_safe_identifiers() -> None:
    result = importer().parse(
        text_lines("Skills\nC++, C#, Node.js, CI/CD\n"),
        member_id="asha",
        file_name="r.txt",
        fmt=ImportFormat.TEXT,
    )
    ids = [i.id for i in result.fact_bank.items]
    assert ids == ["skill-cpp", "skill-csharp", "skill-node.js", "skill-ci-cd"]


def test_markdown_reader_strips_markup() -> None:
    lines = markdown_lines(
        "# Asha\n**Bold** and *italic* with `code` and [link](https://example.com)\n---\n- item"
    )
    assert [(ln.text, ln.heading, ln.bullet) for ln in lines] == [
        ("Asha", True, False),
        ("Bold and italic with code and link (https://example.com)", False, False),
        ("item", False, True),
    ]


def test_latex_reader_ignores_comments_and_preamble() -> None:
    lines = latex_lines(
        "\\newcommand{\\x}{y}\n\\begin{document}\n% secret comment\nHello 50\\% \\\\\n\\end{document}"
    )
    assert [ln.text for ln in lines] == ["Hello 50%"]


def test_detect_format() -> None:
    assert detect_format(Path("a.PDF")) is ImportFormat.PDF
    assert detect_format(Path("a.markdown")) is ImportFormat.MARKDOWN
    with pytest.raises(ValueError, match="unsupported"):
        detect_format(Path("a.odt"))


def test_import_result_type(fixtures_dir: Path) -> None:
    assert isinstance(
        import_resume(fixtures_dir / "asha_test_resume.md", member_id="asha"), ImportResult
    )
    assert FIXTURES.is_dir()
