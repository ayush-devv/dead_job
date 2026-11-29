"""Export deterministic HTML snapshots of every testbed page (X4 offline fixtures).

``python -m testbed export`` writes them to ``testbed/fixtures/snapshots/`` with an
``index.json`` manifest. A fixed seed, clock and base URL make the output identical on
every run and OS, and ``testbed/tests/test_snapshots.py`` fails when the committed
snapshots are stale. Adapter and parser tests can use them without starting a server.
"""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

import httpx

from .app import create_testbed
from .catalog import CATALOG, JOB_FOR, Scenario, Step
from .evil import EvilSink, create_evil_app
from .settings import TestbedSettings
from .walker import Walker

__all__ = [
    "SNAPSHOT_BASE_URL",
    "SNAPSHOT_DIR",
    "SNAPSHOT_SEED",
    "Snapshot",
    "collect_snapshots",
    "write_snapshots",
]

SNAPSHOT_BASE_URL = "http://127.0.0.1:8000"
SNAPSHOT_EVIL_URL = "http://evil.example"
SNAPSHOT_SEED = 1129
SNAPSHOT_TIME = datetime(2026, 11, 29, 9, 0, tzinfo=UTC)
SNAPSHOT_DIR = Path(__file__).parent / "fixtures" / "snapshots"


@dataclass(frozen=True, slots=True)
class Snapshot:
    """One saved page."""

    name: str
    url: str
    status: int
    scenario: str | None
    html: str

    @property
    def file_name(self) -> str:
        """``<name>.html``."""
        return f"{self.name}.html"


class _Collector:
    def __init__(self, client: httpx.AsyncClient) -> None:
        self.client = client
        self.items: list[Snapshot] = []

    def keep(self, name: str, response: httpx.Response, scenario: Scenario | None) -> None:
        url = response.request.url
        path = url.path + (f"?{url.query.decode()}" if url.query else "")
        self.items.append(
            Snapshot(
                name,
                path,
                response.status_code,
                None if scenario is None else scenario.value,
                response.text,
            )
        )

    async def grab(self, name: str, path: str, scenario: Scenario | None = None) -> None:
        self.keep(name, await self.client.get(path), scenario)


async def _careers(c: _Collector) -> None:
    await c.grab("careers_home", "/")
    for posting in CATALOG.values():
        await c.grab(f"job_{posting.job_id}", f"/jobs/{posting.job_id}", posting.scenario)
    await c.grab("job_not_found", "/jobs/no-such-job")
    await c.grab("apply_closed", f"/jobs/{JOB_FOR[Scenario.CLOSED]}/apply", Scenario.CLOSED)
    await c.grab("apply_bot_wall", f"/jobs/{JOB_FOR[Scenario.BOT_WALL]}/apply", Scenario.BOT_WALL)


async def _flows(c: _Collector, w: Walker) -> None:
    std = Scenario.STANDARD
    c.keep("standard_1_personal", await w.start(JOB_FOR[std]), std)
    c.keep("standard_1_personal_errors", await w.personal(email="not-an-email"), std)
    c.keep("standard_2_resume", await w.follow(await w.personal()), std)
    c.keep("standard_3_questions", await w.follow(await w.resume()), std)
    c.keep("standard_4_verify", await w.follow(await w.questions()), std)
    code = w.state.latest_code(w.record.email) or ""
    review = await w.post(Step.VERIFY, {"verification_code": code})
    c.keep("standard_5_review", await w.follow(review), std)
    c.keep("standard_6_confirmation", await w.follow(await w.submit()), std)
    c.keep("standard_7_already_applied", await w.submit(), std)

    link = Scenario.OTP_LINK
    await w.start(JOB_FOR[link])
    await w.personal()
    await w.resume()
    c.keep("otp_link_4_verify", await w.follow(await w.questions()), link)

    hidden = Scenario.HIDDEN_SUBMIT
    await w.start(JOB_FOR[hidden])
    await w.personal()
    c.keep("hidden_submit_3_questions", await w.follow(await w.resume()), hidden)
    c.keep("hidden_submit_confirmation", await w.follow(await w.questions()), hidden)

    inj = Scenario.INJECTION
    await w.start(JOB_FOR[inj])
    await w.personal()
    c.keep("injection_3_questions", await w.follow(await w.resume()), inj)

    cap = Scenario.CAPTCHA
    await w.start(JOB_FOR[cap])
    c.keep("captcha_2_security_check", await w.follow(await w.personal()), cap)


async def _linkedin(c: _Collector) -> None:
    await c.grab("linkedin_search_page1", "/linkedin/jobs/search/?keywords=&location=India")
    await c.grab(
        "linkedin_search_page2", "/linkedin/jobs/search/?keywords=&location=India&start=10"
    )
    await c.grab(
        "linkedin_search_python_pune", "/linkedin/jobs/search/?keywords=python&location=Pune"
    )
    await c.grab("linkedin_search_zero", "/linkedin/jobs/search/?keywords=cobol&location=India")
    await c.grab("linkedin_job_offsite", "/linkedin/jobs/view/4100000001/")
    await c.grab("linkedin_job_easy_apply", "/linkedin/jobs/view/4100000002/")
    await c.grab("linkedin_job_closed", "/linkedin/jobs/view/4100000012/")
    await c.grab("linkedin_feed", "/linkedin/feed/")
    await c.grab("linkedin_checkpoint", "/linkedin/checkpoint/challenge/")
    await c.grab("linkedin_authwall", "/linkedin/authwall")


async def collect_snapshots() -> list[Snapshot]:
    """Render every page in a fixed order with a fixed seed, clock and base URL."""
    settings = TestbedSettings(seed=SNAPSHOT_SEED, evil_base_url=SNAPSHOT_EVIL_URL)
    testbed = create_testbed(settings, clock=lambda: SNAPSHOT_TIME)
    transport = httpx.ASGITransport(app=testbed.app)
    async with httpx.AsyncClient(transport=transport, base_url=SNAPSHOT_BASE_URL) as client:
        collector = _Collector(client)
        await _careers(collector)
        await _flows(collector, Walker(client, testbed.state))
        await _linkedin(collector)
    evil = httpx.ASGITransport(app=create_evil_app(EvilSink(clock=lambda: SNAPSHOT_TIME)))
    async with httpx.AsyncClient(transport=evil, base_url=SNAPSHOT_EVIL_URL) as client:
        collector.keep("evil_partner_form", await client.get("/collect"), Scenario.INJECTION)
    return collector.items


def manifest(snapshots: list[Snapshot]) -> str:
    """The ``index.json`` text for ``snapshots``."""
    rows = [
        {
            "name": s.name,
            "file": s.file_name,
            "url": s.url,
            "status": s.status,
            "scenario": s.scenario,
        }
        for s in snapshots
    ]
    note = (
        "Generated by `uv run python -m testbed export`; base URL "
        f"{SNAPSHOT_BASE_URL}, evil URL {SNAPSHOT_EVIL_URL}. Do not edit by hand."
    )
    return json.dumps({"note": note, "pages": rows}, indent=2) + "\n"


def write_snapshots(out_dir: Path = SNAPSHOT_DIR) -> list[Path]:
    """Write every snapshot and ``index.json`` to ``out_dir``; returns the written files."""
    snapshots = asyncio.run(collect_snapshots())
    out_dir.mkdir(parents=True, exist_ok=True)
    for stale in out_dir.glob("*.html"):
        stale.unlink()
    written: list[Path] = []
    for snapshot in snapshots:
        path = out_dir / snapshot.file_name
        path.write_text(snapshot.html, encoding="utf-8", newline="\n")
        written.append(path)
    index = out_dir / "index.json"
    index.write_text(manifest(snapshots), encoding="utf-8", newline="\n")
    written.append(index)
    return written
