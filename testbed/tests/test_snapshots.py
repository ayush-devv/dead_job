"""The committed HTML snapshots are current and deterministic (X4)."""

from __future__ import annotations

import json
import re
from pathlib import Path

from testbed.export import SNAPSHOT_DIR, collect_snapshots, manifest, write_snapshots
from testbed.signals import CONFIRMATION_TEXT, REVIEW_HEADING

REGENERATE = "regenerate with: uv run python -m testbed export"
EMAIL = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8").replace("\r\n", "\n")


async def test_committed_snapshots_are_current() -> None:
    snapshots = await collect_snapshots()
    committed = {p.name for p in SNAPSHOT_DIR.glob("*.html")}
    assert committed == {s.file_name for s in snapshots}, REGENERATE
    for snapshot in snapshots:
        assert _read(SNAPSHOT_DIR / snapshot.file_name) == snapshot.html, (
            f"{snapshot.file_name} is stale; {REGENERATE}"
        )
    assert _read(SNAPSHOT_DIR / "index.json") == manifest(snapshots), REGENERATE


async def test_snapshots_are_deterministic() -> None:
    first = await collect_snapshots()
    second = await collect_snapshots()
    assert [s.html for s in first] == [s.html for s in second]


def test_manifest_describes_every_page() -> None:
    index = json.loads(_read(SNAPSHOT_DIR / "index.json"))
    pages = {row["name"]: row for row in index["pages"]}
    assert pages["standard_6_confirmation"]["url"].endswith("/confirmation")
    assert pages["apply_bot_wall"]["status"] == 403
    assert pages["apply_closed"]["status"] == 410
    assert pages["job_not_found"]["status"] == 404
    assert pages["standard_1_personal_errors"]["status"] == 422
    assert pages["hidden_submit_confirmation"]["scenario"] == "hidden_submit"
    assert CONFIRMATION_TEXT in _read(SNAPSHOT_DIR / "hidden_submit_confirmation.html")
    assert REVIEW_HEADING in _read(SNAPSHOT_DIR / "standard_5_review.html")


def test_snapshots_use_only_synthetic_data() -> None:
    allowed = {
        "asha.test@example.com",
        "careers@example.com",
        "placeholder.labs.hr@freemail.example",
    }
    for path in SNAPSHOT_DIR.glob("*.html"):
        found = set(EMAIL.findall(_read(path)))
        assert found <= allowed, path


def test_write_snapshots(tmp_path: Path) -> None:
    out = tmp_path / "snaps"
    (out).mkdir()
    (out / "stale.html").write_text("old", encoding="utf-8")
    written = write_snapshots(out)
    assert not (out / "stale.html").exists()
    assert out / "index.json" in written
    assert {p.name for p in out.glob("*.html")} == {p.name for p in SNAPSHOT_DIR.glob("*.html")}
    sample = out / "standard_5_review.html"
    assert sample.read_bytes() == (SNAPSHOT_DIR / sample.name).read_bytes().replace(b"\r\n", b"\n")
