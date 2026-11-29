"""The resume module's CLI groups: ``profile``, ``ats`` and ``render``."""

from __future__ import annotations

import json
from pathlib import Path

from typer.testing import CliRunner

from snoozehire.cli import discover_command_groups
from snoozehire.profile import FileQaBankStore, QaBank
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
