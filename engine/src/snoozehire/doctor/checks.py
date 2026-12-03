"""The ``snoozehire doctor`` checks (ON7, TM3, R4, X5, C8, C11, ADR-0001, ADR-0005).

:class:`Doctor` runs every check against one built engine and one member:

* ``version``, ``config``;
* ``store``, ``schema``, ``mail`` and ``claude token``: the console's
  :class:`~snoozehire.app.console.EngineHealthProbe`, plus the schema revision;
* ``caps``: the kill switch, pauses and today's budgets
  (:func:`~snoozehire.policy.report.policy_status`);
* ``browser``: on the team server, the member's worker Chromium answers over CDP; on a
  laptop, Playwright's Chromium is installed and the member's persistent profile exists;
* ``pdf``: the built-in template renders a synthetic resume that parses back (C8);
* ``latex``: a TeX engine for ``.tex`` templates (optional, so only a warning);
* ``adapter <name>``: each tier-1 adapter's contract version and R4 health;
* ``tools``: every engine tool has a handler.

A check that raises becomes a ``fail`` that carries only the exception's type name, so a
message quoting a server reply or a config value never reaches the terminal or a model's
context (SEC1). The doctor never migrates the schema, changes a pause or touches the
kill switch.
"""

from __future__ import annotations

import asyncio
import subprocess
import sys
import tempfile
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import TYPE_CHECKING, Protocol, cast
from urllib.parse import urlsplit

import httpx
from pydantic import JsonValue

import snoozehire
from snoozehire.browser.runtime import default_profile_dir, validate_cdp_url
from snoozehire.browser.settings import BrowserMode
from snoozehire.contracts.adapters import CONTRACT_VERSION
from snoozehire.contracts.config import RunMode
from snoozehire.contracts.errors import ConfigError
from snoozehire.contracts.resume import (
    ContactInfo,
    OutputFormat,
    ResumeSection,
    TailoredLine,
    TailoredResume,
)
from snoozehire.contracts.tools import ToolName
from snoozehire.policy.report import policy_status
from snoozehire.render.latex import find_toolchain
from snoozehire.render.renderer import ResumeRenderer
from snoozehire.store.migrations import current_revision, head_revision

if TYPE_CHECKING:  # pragma: no cover
    from snoozehire.app.engine import Engine

__all__ = [
    "BrowserProbe",
    "CheckStatus",
    "Doctor",
    "DoctorCheck",
    "LocalBrowserProbe",
    "diagnose",
    "exit_code",
    "install_chromium",
    "open_engine",
    "render_text",
]

MIGRATE = "snoozehire store migrate"


class CheckStatus(StrEnum):
    """How one check went."""

    OK = "ok"
    WARN = "warn"
    """Works, but something needs the member's attention (a pause, an optional tool)."""
    FAIL = "fail"


@dataclass(frozen=True, slots=True)
class DoctorCheck:
    """One check result: never a secret, never an exception message."""

    name: str
    status: CheckStatus
    detail: str
    fix: str = ""

    def to_json(self) -> dict[str, JsonValue]:
        """The result as JSON."""
        return {
            "name": self.name,
            "status": self.status.value,
            "detail": self.detail,
            "fix": self.fix,
        }


def _ok(name: str, detail: str) -> DoctorCheck:
    return DoctorCheck(name, CheckStatus.OK, detail)


def _warn(name: str, detail: str, fix: str) -> DoctorCheck:
    return DoctorCheck(name, CheckStatus.WARN, detail, fix)


def _fail(name: str, detail: str, fix: str) -> DoctorCheck:
    return DoctorCheck(name, CheckStatus.FAIL, detail, fix)


# --------------------------------------------------------------------------- browser


class CdpUnavailable(Exception):
    """Nothing usable answers at the CDP endpoint."""


class BrowserProbe(Protocol):
    """How the doctor looks at a browser without opening a page."""

    async def cdp_browser(self, cdp_url: str) -> str:
        """The browser product answering at ``cdp_url`` (raises when none answers)."""
        ...

    async def chromium_executable(self) -> Path | None:
        """Playwright's Chromium executable when it is installed, else None."""
        ...


class LocalBrowserProbe:
    """The real probe: the DevTools ``/json/version`` endpoint (what Playwright's
    ``connect_over_cdp`` reads first) and Playwright's own Chromium path."""

    def __init__(
        self, *, transport: httpx.AsyncBaseTransport | None = None, timeout_s: float = 5.0
    ) -> None:
        self._transport = transport
        self._timeout = timeout_s

    async def cdp_browser(self, cdp_url: str) -> str:
        """GET ``/json/version`` on the endpoint (no proxy, no redirects)."""
        parts = urlsplit(cdp_url)
        scheme = {"ws": "http", "wss": "https"}.get(parts.scheme, parts.scheme)
        async with httpx.AsyncClient(
            transport=self._transport,
            timeout=self._timeout,
            follow_redirects=False,
            trust_env=False,
        ) as client:
            response = await client.get(f"{scheme}://{parts.netloc}/json/version")
        if response.status_code != 200:
            msg = f"HTTP {response.status_code}"
            raise CdpUnavailable(msg)
        data: object = response.json()
        if not isinstance(data, dict):
            msg = "not a DevTools endpoint"
            raise CdpUnavailable(msg)
        payload = cast("dict[str, object]", data)
        if not payload.get("webSocketDebuggerUrl"):
            msg = "no DevTools websocket"
            raise CdpUnavailable(msg)
        return str(payload.get("Browser") or "a Chromium browser")

    async def chromium_executable(self) -> Path | None:
        """Start Playwright's local driver (no network) and read Chromium's path."""
        from playwright.async_api import async_playwright

        async with async_playwright() as playwright:
            path = Path(playwright.chromium.executable_path)
        return path if await asyncio.to_thread(path.is_file) else None


def install_chromium() -> int:
    """``python -m playwright install chromium`` for this engine (ADR-0011); downloads
    Chromium, so it only runs when the member asks (``--install-browsers``)."""
    argv = [sys.executable, "-m", "playwright", "install", "chromium"]
    return subprocess.run(argv, check=False).returncode  # noqa: S603 - fixed argv


# --------------------------------------------------------------------------- render sample


def _sample(member_id: str) -> tuple[TailoredResume, ContactInfo]:
    """A synthetic one-page resume (persona Asha Test): checks the toolchain, not data."""

    def line(text: str, fact: str) -> TailoredLine:
        return TailoredLine(text=text, fact_ids=[fact])

    resume = TailoredResume(
        member_id=member_id,
        fact_bank_version=1,
        iteration=1,
        sections=[
            ResumeSection(
                name="Summary", lines=[line("Backend engineer building Python APIs", "s-1")]
            ),
            ResumeSection(
                name="Experience",
                lines=[
                    line("Software Engineer, Example Corp | Jul 2022 - Present", "r-1"),
                    line("Built a FastAPI service handling 2,000 requests per second", "b-1"),
                    line("Cut PostgreSQL query latency by 40% with better indexes", "b-2"),
                ],
            ),
            ResumeSection(
                name="Education",
                lines=[line("B.Tech in Computer Science, Example University | 2021", "e-1")],
            ),
            ResumeSection(
                name="Skills", lines=[line("Python, FastAPI, PostgreSQL, Docker", "k-1")]
            ),
        ],
    )
    contact = ContactInfo(full_name="Asha Test", email="asha.test@example.com", city="Pune")
    return resume, contact


# --------------------------------------------------------------------------- the doctor

_CONNECTOR_FIXES = {
    "store": "check the data directory is readable (or SNOOZEHIRE_DATA_DIR)",
    "claude token": "paste a fresh token from `claude setup-token` in the console (setup)",
    "mail": "re-enter the Gmail address and app password in the console (setup)",
}


class Doctor:
    """Every ON7 check for one member of one engine."""

    def __init__(
        self,
        engine: Engine,
        member_id: str,
        *,
        browser: BrowserProbe | None = None,
        renderer: ResumeRenderer | None = None,
        toolchain: Callable[[], list[str] | None] = find_toolchain,
    ) -> None:
        self._engine = engine
        self._member = member_id
        self._browser = browser or LocalBrowserProbe()
        self._renderer = renderer or ResumeRenderer()
        self._toolchain = toolchain
        self._schema_ok = False

    async def run(self) -> list[DoctorCheck]:
        """Run every check; one failing check never stops the others."""
        results = [
            _ok(
                "version",
                f"snoozehire {snoozehire.__version__}, adapter contract {CONTRACT_VERSION}",
            )
        ]
        steps: list[tuple[str, str, Callable[[], Awaitable[list[DoctorCheck]]]]] = [
            ("config", "snoozehire config validate", self._config),
            ("store", _CONNECTOR_FIXES["store"], self._connectors),
            ("caps", MIGRATE, self._caps),
            ("browser", "see docs/user/quickstart.md (browser)", self._browser_check),
            ("pdf", "reinstall: uv tool install --reinstall snoozehire", self._pdf),
            ("latex", "install tectonic (tectonic-typesetting.github.io)", self._latex),
            ("adapters", MIGRATE, self._adapters),
            ("tools", "reinstall: uv tool install --reinstall snoozehire", self._tools),
        ]
        for name, fix, step in steps:
            results.extend(await _guard(name, fix, step))
        return results

    async def _config(self) -> list[DoctorCheck]:
        try:
            self._engine.configs.get(self._member)
        except ConfigError as exc:
            count = len(exc.issues) or 1
            detail = f"the config of {self._member!r} has {count} problem(s)"
            return [_fail("config", detail, "snoozehire config validate")]
        return [_ok("config", f"the config of {self._member!r} is valid")]

    async def _connectors(self) -> list[DoctorCheck]:
        from snoozehire.app.console import EngineHealthProbe

        results: list[DoctorCheck] = []
        for health in await EngineHealthProbe(self._engine).check(self._member):
            if health.name in {"linkedin", "naukri"}:
                # Not signed in yet is normal before setup (and Naukri is optional): a
                # warning, never a failure, and never taken for the mail check.
                site = "LinkedIn" if health.name == "linkedin" else "Naukri"
                fix = f"sign in from the console's setup ({site} step)"
                results.append(
                    _ok(health.name, health.detail)
                    if health.ok
                    else _warn(health.name, health.detail, fix)
                )
                continue
            name = {"store": "store", "claude_code": "claude token"}.get(health.name, "mail")
            if health.ok:
                results.append(_ok(name, health.detail or "connected"))
            else:
                detail = health.detail or "not working"
                results.append(_fail(name, detail, _CONNECTOR_FIXES[name]))
            if name == "store":
                results.extend(await _guard("schema", MIGRATE, self._schema))
        if self._engine.mail(self._member) is None:
            results.append(
                _warn(
                    "mail",
                    "mail is not set up (no OTP codes, outreach or job mail)",
                    _CONNECTOR_FIXES["mail"],
                )
            )
        return results

    async def _schema(self) -> list[DoctorCheck]:
        current, head = await current_revision(self._engine.db), head_revision()
        if current == head:
            self._schema_ok = True
            return [_ok("schema", f"database schema at {head}")]
        if current is None:
            return [_fail("schema", "the database has no SnoozeHire tables yet", MIGRATE)]
        return [_fail("schema", f"database schema at {current}, the engine needs {head}", MIGRATE)]

    def _needs_schema(self, name: str) -> list[DoctorCheck]:
        return [_fail(name, "skipped: the database schema is not current", MIGRATE)]

    async def _caps(self) -> list[DoctorCheck]:
        if not self._schema_ok:
            return self._needs_schema("caps")
        report = await policy_status(self._engine.policy, self._member)
        if report.kill_switch_engaged:
            fix = "find out why it was engaged, then: snoozehire policy release"
            return [_fail("caps", "kill switch ENGAGED: nothing runs", fix)]
        if report.pauses:
            paused = ", ".join(f"{m} ({r.value})" for m, r in sorted(report.pauses.items()))
            fix = "resume in the console, or: snoozehire policy resume <module>"
            return [_warn("caps", f"paused: {paused}", fix)]
        used_up = report.exhausted()
        if used_up:
            names = ", ".join(
                f"{b.kind.value}{f' [{b.subject}]' if b.subject else ''} {b.used:g}/{b.limit:g}"
                for b in used_up
                if b.limit is not None
            )
            return [_warn("caps", f"used up today: {names}", "budgets reset at local midnight")]
        count = len(report.budgets)
        return [
            _ok("caps", f"kill switch off, nothing paused, {count} budget counter(s) in limits")
        ]

    async def _browser_check(self) -> list[DoctorCheck]:
        try:
            settings = self._engine.sessions.browser_settings(self._member)
        except Exception as exc:
            detail = f"no browser for {self._member!r} on this engine ({type(exc).__name__})"
            return [
                _fail("browser", detail, "add the member's worker: snoozehire server member add")
            ]
        if settings.mode is BrowserMode.CDP:
            return [await self._cdp(settings.cdp_url)]
        executable = await self._browser.chromium_executable()
        if executable is None:
            return [
                _fail(
                    "browser",
                    "Playwright's Chromium is not installed",
                    "snoozehire doctor --install-browsers",
                )
            ]
        if settings.mode is BrowserMode.EPHEMERAL:
            return [
                _warn(
                    "browser",
                    "Chromium installed; ephemeral profile (sign-ins are not kept)",
                    "use the persistent browser mode for real runs",
                )
            ]
        profile = settings.profile_dir or default_profile_dir(
            self._engine.settings.data_dir, self._member
        )
        if not await asyncio.to_thread(_has_files, profile):
            fix = "sign in once from the console's setup (LinkedIn step) so the profile is created"
            return [
                _warn("browser", f"Chromium installed; no browser profile yet at {profile}", fix)
            ]
        return [_ok("browser", f"Chromium installed; persistent profile at {profile}")]

    async def _cdp(self, cdp_url: str | None) -> DoctorCheck:
        fix = "start the member's worker: docker compose up -d (in the install directory)"
        if not cdp_url:
            return _fail("browser", "CDP mode without a CDP URL", "check workers.json")
        try:
            url = validate_cdp_url(cdp_url)
        except ValueError:
            return _fail(
                "browser", "the CDP URL is not on an internal network", "check workers.json"
            )
        try:
            product = await self._browser.cdp_browser(url)
        except Exception as exc:
            detail = f"the worker browser does not answer over CDP ({type(exc).__name__})"
            return _fail("browser", detail, fix)
        return _ok("browser", f"attached over CDP: {product}")

    async def _pdf(self) -> list[DoctorCheck]:
        resume, contact = _sample(self._member)

        def render() -> tuple[bool, int, list[str]]:
            with tempfile.TemporaryDirectory(prefix="snoozehire-doctor-") as tmp:
                artifact = self._renderer.render(
                    resume, contact, fmt=OutputFormat.PDF, out_dir=Path(tmp)
                )
            check = artifact.parse_check
            if check is None:
                return False, artifact.page_count, ["no parse check ran"]
            return check.passed, artifact.page_count, list(check.issues)

        passed, pages, issues = await asyncio.to_thread(render)
        if passed:
            return [_ok("pdf", f"the built-in template renders and parses back ({pages} page(s))")]
        detail = "the rendered PDF does not parse back: " + ("; ".join(issues) or "unreadable")
        return [_fail("pdf", detail, "reinstall: uv tool install --reinstall snoozehire")]

    async def _latex(self) -> list[DoctorCheck]:
        command = self._toolchain()
        if command:
            return [_ok("latex", f"{Path(command[0]).name} found (for .tex resume templates)")]
        detail = "no TeX engine (tectonic or pdflatex); only a .tex resume template needs one"
        return [_warn("latex", detail, "install tectonic (tectonic-typesetting.github.io)")]

    async def _adapters(self) -> list[DoctorCheck]:
        engine_major, engine_minor = _contract(CONTRACT_VERSION)
        results: list[DoctorCheck] = []
        for adapter in self._engine.executor.adapters:
            name, version = f"adapter {adapter.name}", adapter.contract_version
            try:
                major, minor = _contract(version)
            except ValueError:
                major, minor = -1, 0
            if major != engine_major or minor > engine_minor:
                detail = f"implements contract {version}; this engine speaks {CONTRACT_VERSION}"
                results.append(_fail(name, detail, "update SnoozeHire or remove this adapter"))
                continue
            if not self._schema_ok:
                results.append(_ok(name, f"contract {version}, {adapter.portal.value}"))
                continue
            status = await self._engine.auto_pause.adapter_status(adapter.name)
            if status == "degraded":
                detail = f"contract {version}; degraded after repeated failures (R4)"
                fix = "check the portal, then resume apply in the console"
                results.append(_warn(name, detail, fix))
            else:
                results.append(_ok(name, f"contract {version}, {adapter.portal.value}, {status}"))
        return results

    async def _tools(self) -> list[DoctorCheck]:
        missing = sorted(t.value for t in set(ToolName) - set(self._engine.tool_names()))
        if missing:
            fix = "reinstall: uv tool install --reinstall snoozehire"
            return [_fail("tools", f"no handler for: {', '.join(missing)}", fix)]
        return [_ok("tools", f"all {len(ToolName)} engine tools have a handler")]


def _has_files(directory: Path) -> bool:
    return directory.is_dir() and any(directory.iterdir())


def _contract(version: str) -> tuple[int, int]:
    major, _, minor = version.partition(".")
    return int(major), int(minor or "0")


async def _guard(
    name: str, fix: str, step: Callable[[], Awaitable[list[DoctorCheck]]]
) -> list[DoctorCheck]:
    try:
        return await step()
    except Exception as exc:
        return [_fail(name, f"the check failed ({type(exc).__name__})", fix)]


# --------------------------------------------------------------------------- entry points


def open_engine(data_dir: Path, mode: RunMode) -> Engine:
    """The engine ``console serve`` would build for ``data_dir`` (its vault included);
    nothing is migrated or started."""
    from snoozehire.app.console import open_database
    from snoozehire.app.engine import EngineSettings, build_engine
    from snoozehire.config import FileConfigProvider
    from snoozehire.config.paths import kek_path
    from snoozehire.vault import open_secret_store

    settings = EngineSettings.from_env(data_dir, mode=mode)
    db = open_database(settings)
    secrets = open_secret_store(mode, db=db, kek_file=kek_path(data_dir))
    configs = FileConfigProvider(data_dir, mode=mode)
    return build_engine(settings, configs=configs, secrets=secrets, db=db)


async def diagnose(
    data_dir: Path, mode: RunMode, member_id: str, *, browser: BrowserProbe | None = None
) -> list[DoctorCheck]:
    """Build the engine for ``data_dir``, run every check for ``member_id``, close it."""
    try:
        engine = open_engine(data_dir, mode)
    except Exception as exc:
        detail = f"the engine could not start ({type(exc).__name__})"
        fix = "check the data directory and the config: snoozehire config validate"
        return [
            _ok("version", f"snoozehire {snoozehire.__version__}"),
            _fail("engine", detail, fix),
        ]
    try:
        return await Doctor(engine, member_id, browser=browser).run()
    finally:
        await engine.close()


def exit_code(checks: list[DoctorCheck]) -> int:
    """1 when any check failed (warnings pass), else 0."""
    return 1 if any(c.status is CheckStatus.FAIL for c in checks) else 0


def render_text(checks: list[DoctorCheck]) -> list[str]:
    """One line per check, a ``fix:`` line under each warning or failure, and a total."""
    labels = {CheckStatus.OK: "ok", CheckStatus.WARN: "WARN", CheckStatus.FAIL: "FAIL"}
    width = max((len(c.name) for c in checks), default=0)
    lines: list[str] = []
    for check in checks:
        lines.append(f"{labels[check.status]:<5} {check.name:<{width}}  {check.detail}")
        if check.fix and check.status is not CheckStatus.OK:
            lines.append(f"{'':<5} {'':<{width}}  fix: {check.fix}")
    counts = {status: sum(c.status is status for c in checks) for status in CheckStatus}
    lines.append(
        f"{counts[CheckStatus.OK]} ok, {counts[CheckStatus.WARN]} warning(s), "
        f"{counts[CheckStatus.FAIL]} failed"
    )
    return lines
