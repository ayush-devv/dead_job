"""The resume module's CLI groups: ``profile``, ``ats`` and ``render``."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

from typer.testing import CliRunner

from snoozehire.cli import discover_command_groups
from snoozehire.contracts.resume import Profile
from snoozehire.profile import FileFactBankProvider, FileQaBankStore, QaBank
from snoozehire.profile.cli import app as profile_app
from snoozehire.render.cli import app as render_app
from snoozehire.scoring.cli import app as ats_app

from .conftest import rich_bank

runner = CliRunner()


def test_groups_are_discovered() -> None:
    names = {g.name for g in discover_command_groups(strict=True)}
    assert {"profile", "ats", "render"} <= names


def test_profile_import_and_save(fixtures_dir: Path, tmp_path: Path) -> None:
    result = runner.invoke(
        profile_app,
        [
            "import",
            str(fixtures_dir / "asha_test_resume.md"),
            "-m",
            "asha",
            "--data-dir",
            str(tmp_path),
            "--save",
        ],
    )
    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    assert payload["contact"]["email"] == "asha.test@example.com"
    assert any(f["id"] == "role-1" for f in payload["facts"])
    assert (tmp_path / "asha" / "fact_bank" / "v0001.json").is_file()


def test_qa_commands(tmp_path: Path) -> None:
    bank = QaBank("asha")
    bank.add("How did you hear about us?", "LinkedIn")
    source = tmp_path / "answers.json"
    source.write_text(bank.export_json(), "utf-8")
    common = ["-m", "asha", "--data-dir", str(tmp_path / "data")]
    imported = runner.invoke(profile_app, ["qa", "import", str(source), *common])
    assert imported.exit_code == 0, imported.output
    assert "added 1" in imported.stdout
    again = runner.invoke(profile_app, ["qa", "import", str(source), *common])
    assert "skipped 1" in again.stdout
    listed = runner.invoke(profile_app, ["qa", "list", *common])
    assert 'how did you hear about us: "LinkedIn"' in listed.stdout
    stats = runner.invoke(profile_app, ["qa", "stats", *common])
    assert json.loads(stats.stdout)["total"] == 1
    exported = runner.invoke(profile_app, ["qa", "export", "--format", "csv", *common])
    assert exported.stdout.startswith("key,question,answer")
    bad = runner.invoke(profile_app, ["qa", "export", "--format", "xml", *common])
    assert bad.exit_code != 0
    assert len(FileQaBankStore(tmp_path / "data").load("asha")) == 1


def test_ats_score(fixtures_dir: Path, tmp_path: Path) -> None:
    jd = tmp_path / "jd.txt"
    jd.write_text(
        "Backend Engineer II\nRequirements:\n- Python and FastAPI\n- Kubernetes\n", "utf-8"
    )
    bank = tmp_path / "bank.json"
    bank.write_text(rich_bank().model_dump_json(), "utf-8")
    result = runner.invoke(
        ats_app, ["score", str(fixtures_dir / "asha_test_resume.md"), str(jd), "--bank", str(bank)]
    )
    assert result.exit_code == 0, result.output
    report = json.loads(result.stdout)
    assert "Python" in report["matched_keywords"]
    assert report["genuine_gaps"] == ["Kubernetes"]
    own = runner.invoke(ats_app, ["score", str(fixtures_dir / "asha_test_resume.md"), str(jd)])
    assert own.exit_code == 0, own.output


def test_render_master_and_check(tmp_path: Path) -> None:
    bank = tmp_path / "bank.json"
    bank.write_text(rich_bank().model_dump_json(), "utf-8")
    rendered = runner.invoke(
        render_app,
        [
            "master",
            str(bank),
            "--name",
            "Asha Test",
            "--email",
            "asha.test@example.com",
            "--out-dir",
            str(tmp_path / "out"),
        ],
    )
    assert rendered.exit_code == 0, rendered.output
    artifact = json.loads(rendered.stdout)
    assert artifact["parse_check"]["extractable"]
    checked = runner.invoke(render_app, ["check", artifact["path"]])
    assert checked.exit_code == 0, checked.output
    broken = tmp_path / "broken.pdf"
    broken.write_bytes(b"%PDF-1.4 nope")
    assert runner.invoke(render_app, ["check", str(broken)]).exit_code == 2


# --------------------------------------------------------------------------- profile edit/show


def _show(common: list[str], *extra: str) -> dict[str, object]:
    shown = runner.invoke(profile_app, ["show", *common, *extra])
    assert shown.exit_code == 0, shown.output
    return json.loads(shown.stdout)


def test_profile_edit_and_show_keep_versions(tmp_path: Path) -> None:
    """ON3, ON4, ON11: ``profile edit`` saves a new version per change; ``show`` prints
    any version, and years per skill go onto the fact bank's existing skills."""
    asyncio.run(FileFactBankProvider(tmp_path).save(rich_bank()))
    common = ["-m", "asha", "--data-dir", str(tmp_path)]
    assert runner.invoke(profile_app, ["show", *common]).exit_code == 2  # nothing yet

    created = runner.invoke(
        profile_app,
        [
            "edit",
            *common,
            "--name",
            "Asha Test",
            "--email",
            "asha.test@example.com",
            "--country",
            "in",
            "--work-auth",
            "IN=citizen",
            "--work-auth",
            "us=needs_sponsorship",
            "--notice-days",
            "30",
            "--expected-pay",
            "2400000 INR year",
            "--relocate",
            "--answer",
            "eeo_gender=Woman",
            "--answer",
            "How did you hear about us?=LinkedIn",
            "--skill-years",
            "docker=2",
        ],
    )
    assert created.exit_code == 0, created.output
    assert "saved profile version 1" in created.output
    assert "saved fact bank version 2" in created.output
    document = _show(common)
    profile = Profile.model_validate(document["profile"])
    assert profile.version == 1
    assert profile.contact.country == "IN"
    assert [(w.country, w.citizen, w.needs_sponsorship) for w in profile.work_authorization] == [
        ("IN", True, False),
        ("US", False, True),
    ]
    assert profile.notice_period_days == 30
    assert profile.expected_pay is not None
    assert (profile.expected_pay.min_amount, profile.expected_pay.currency) == (2_400_000, "INR")
    assert profile.willing_to_relocate
    assert profile.standing_answers == {
        "eeo_gender": "Woman",
        "how did you hear about us": "LinkedIn",
    }
    assert document["skill_years"] == {
        "Python": 4.0,
        "FastAPI": 2.5,
        "PostgreSQL": 3.0,
        "Docker": 2.0,
        "AWS": None,
        "Redis": None,
    }

    edited = runner.invoke(
        profile_app,
        ["edit", *common, "--work-auth", "US=clear", "--notice-days", "60", "--no-relocate"],
    )
    assert edited.exit_code == 0, edited.output
    assert "saved profile version 2" in edited.output
    latest = Profile.model_validate(_show(common)["profile"])
    assert [w.country for w in latest.work_authorization] == ["IN"]
    assert (latest.notice_period_days, latest.willing_to_relocate) == (60, False)
    first = Profile.model_validate(_show(common, "--version", "1")["profile"])
    assert [w.country for w in first.work_authorization] == ["IN", "US"]  # kept (ON11)

    same = runner.invoke(profile_app, ["edit", *common, "--notice-days", "60"])
    assert same.exit_code == 0, same.output
    assert "nothing changed" in same.output


def test_profile_edit_from_a_show_document(tmp_path: Path) -> None:
    asyncio.run(FileFactBankProvider(tmp_path).save(rich_bank()))
    common = ["-m", "asha", "--data-dir", str(tmp_path)]
    base = ["--name", "Asha Test", "--email", "asha.test@example.com"]
    assert runner.invoke(profile_app, ["edit", *common, *base]).exit_code == 0
    document = _show(common)
    body = document["profile"]
    assert isinstance(body, dict)
    body["work_authorization"] = [{"country": "GB", "authorized": True, "needs_sponsorship": False}]
    body["standing_answers"] = {"gdpr_consent": "Yes"}
    years = document["skill_years"]
    assert isinstance(years, dict)
    years["Redis"] = 1.5
    source = tmp_path / "profile.json"
    source.write_text(json.dumps(document), "utf-8")
    result = runner.invoke(profile_app, ["edit", *common, "--file", str(source)])
    assert result.exit_code == 0, result.output
    after = _show(common)
    profile = Profile.model_validate(after["profile"])
    assert profile.version == 2
    assert profile.authorization_for("GB") is not None
    assert profile.standing_answers == {"gdpr_consent": "Yes"}
    skill_years = after["skill_years"]
    assert isinstance(skill_years, dict)
    assert skill_years["Redis"] == 1.5


def test_profile_edit_sets_years_without_a_profile(tmp_path: Path) -> None:
    asyncio.run(FileFactBankProvider(tmp_path).save(rich_bank()))
    common = ["-m", "asha", "--data-dir", str(tmp_path)]
    result = runner.invoke(profile_app, ["edit", *common, "--skill-years", "Redis=1"])
    assert result.exit_code == 0, result.output
    assert "saved fact bank version 2" in result.output
    assert not (tmp_path / "asha" / "profile").exists()
    missing = runner.invoke(profile_app, ["show", *common, "--version", "3"])
    assert missing.exit_code == 2


def test_profile_edit_refuses_bad_input(tmp_path: Path) -> None:
    asyncio.run(FileFactBankProvider(tmp_path).save(rich_bank()))
    common = ["-m", "asha", "--data-dir", str(tmp_path)]
    no_name = runner.invoke(profile_app, ["edit", *common, "--work-auth", "IN=citizen"])
    assert no_name.exit_code == 2
    assert "contact" in no_name.output
    base = ["--name", "Asha Test", "--email", "asha.test@example.com"]
    for extra, message in [
        (["--work-auth", "India=citizen"], "use COUNTRY=STATUS"),
        (["--work-auth", "IN=maybe"], "STATUS is one of"),
        (["--expected-pay", "lots"], "AMOUNT CURRENCY"),
        (["--skill-years", "Rust=3"], "not a skill in your fact bank"),
        (["--skill-years", "Python=99"], "between 0 and 60"),
        (["--answer", "no-equals-sign"], "use KEY=VALUE"),
    ]:
        result = runner.invoke(profile_app, ["edit", *common, *base, *extra])
        assert result.exit_code == 2, (extra, result.output)
        assert message in result.output, (extra, result.output)
    assert not (tmp_path / "asha" / "profile").exists()  # nothing was saved
