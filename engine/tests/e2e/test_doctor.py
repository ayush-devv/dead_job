"""``snoozehire doctor`` (ON7, H8): every check on a real engine with fakes.

The engine is the real one (SQLite store, policy, adapters, tool registry) with a
``FakeDriver``, an in-memory vault and a fake mailbox. The worker browser's CDP endpoint
is an ``httpx.MockTransport`` and the local Chromium is a fake probe, so nothing opens a
socket, starts a browser or calls a model.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable, Sequence
from pathlib import Path

import httpx
import pytest
from typer.testing import CliRunner

from snoozehire.adapters import default_adapters
from snoozehire.app import Engine, EngineSettings, build_engine
from snoozehire.app.console import open_database
from snoozehire.browser.runtime import default_profile_dir
from snoozehire.browser.settings import BrowserMode, BrowserSettings
from snoozehire.cli import get_app
from snoozehire.config import StaticConfigProvider
from snoozehire.contracts.adapters import ApplyAdapter
from snoozehire.contracts.config import RunMode
from snoozehire.contracts.connectors import ConnectorHealth, MailConnector
from snoozehire.contracts.driver import FakeDriver
from snoozehire.contracts.policy import ModuleName, PauseReason
from snoozehire.doctor import checks
from snoozehire.doctor.checks import (
    BrowserProbe,
    CheckStatus,
    Doctor,
    DoctorCheck,
    LocalBrowserProbe,
)
from snoozehire.render.latex import find_toolchain
from snoozehire.store.db import Database
from snoozehire.store.migrations import current_revision, upgrade
from tests.console.fakes import FakeMailConnector
from tests.e2e.conftest import MEMBER, asha_config
from tests.mail.fakes import MemorySecretStore

pytestmark = pytest.mark.e2e

CDP_URL = "http://worker-asha:9222"
LEAKY = "imap said: password hunter2 rejected"


def _cdp_ok(request: httpx.Request) -> httpx.Response:
    assert request.url.path == "/json/version"
    return httpx.Response(
        200,
        json={
            "Browser": "Chrome/131.0.0.0",
            "webSocketDebuggerUrl": "ws://worker-asha:9222/devtools/browser/x",
        },
    )


def _cdp_down(request: httpx.Request) -> httpx.Response:
    msg = f"connection refused: {LEAKY}"
    raise httpx.ConnectError(msg, request=request)


class FakeChromium:
    """The local Chromium probe: installed or not."""

    def __init__(self, executable: Path | None) -> None:
        self.executable = executable

    async def cdp_browser(self, cdp_url: str) -> str:
        raise AssertionError(cdp_url)  # laptop mode never attaches over CDP

    async def chromium_executable(self) -> Path | None:
        return self.executable


class BrokenMail(FakeMailConnector):
    async def health(self) -> ConnectorHealth:
        return ConnectorHealth(name=self.name, ok=False, detail="imap login failed")


class FutureAdapter:
    """An adapter built for a newer, incompatible adapter contract (X5)."""

    def __init__(self, inner: ApplyAdapter) -> None:
        self._inner = inner

    def __getattr__(self, item: str) -> object:
        return getattr(self._inner, item)

    @property
    def name(self) -> str:
        return "future"

    @property
    def contract_version(self) -> str:
        return "2.0"


def _engine(
    data_dir: Path,
    *,
    browser: BrowserSettings | None = None,
    mail: MailConnector | None = None,
    adapters: Sequence[ApplyAdapter] | None = None,
) -> Engine:
    settings = EngineSettings(
        data_dir=data_dir,
        browser=browser or BrowserSettings(mode=BrowserMode.CDP, cdp_url=CDP_URL),
    )
    return build_engine(
        settings,
        configs=StaticConfigProvider([asha_config()]),
        driver=FakeDriver(),
        secrets=MemorySecretStore(),
        mail=lambda member_id: mail,
        db=open_database(settings),
        adapters=adapters,
    )


def _migrate(data_dir: Path) -> None:
    async def main() -> None:
        engine = _engine(data_dir)
        try:
            await upgrade(engine.db)
        finally:
            await engine.close()

    asyncio.run(main())


def _by_name(results: list[DoctorCheck]) -> dict[str, DoctorCheck]:
    return {r.name: r for r in results}


def _cli(
    monkeypatch: pytest.MonkeyPatch,
    data_dir: Path,
    *,
    transport: Callable[[httpx.Request], httpx.Response] = _cdp_ok,
    mail: MailConnector | None = None,
    args: Sequence[str] = (),
) -> tuple[int, str]:
    monkeypatch.setenv("SNOOZEHIRE_STRICT_CLI", "1")

    def open_engine(root: Path, mode: RunMode) -> Engine:
        assert mode is RunMode.LAPTOP
        return _engine(root, mail=mail or FakeMailConnector())

    monkeypatch.setattr(checks, "open_engine", open_engine)
    monkeypatch.setattr(
        checks,
        "LocalBrowserProbe",
        lambda: LocalBrowserProbe(transport=httpx.MockTransport(transport)),
    )
    result = CliRunner().invoke(
        get_app(), ["doctor", "--member", MEMBER, "--data-dir", str(data_dir), *args]
    )
    return result.exit_code, result.output


# --------------------------------------------------------------------------- the CLI


def test_cli_runs_every_on7_check_and_passes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _migrate(tmp_path)
    code, output = _cli(monkeypatch, tmp_path, args=["--json"])
    assert code == 0, output
    results = {r["name"]: r for r in json.loads(output)}
    for name in ("version", "config", "store", "schema", "mail", "caps", "browser", "pdf"):
        assert results[name]["status"] == "ok", results[name]
    assert results["latex"]["status"] in {"ok", "warn"}  # optional toolchain
    assert results["browser"]["detail"] == "attached over CDP: Chrome/131.0.0.0"
    assert "parses back" in str(results["pdf"]["detail"])
    for adapter in default_adapters():
        entry = results[f"adapter {adapter.name}"]
        assert entry["status"] == "ok"
        assert "contract 1.0" in str(entry["detail"])
    assert results["tools"]["status"] == "ok"


def test_cli_fails_on_the_kill_switch_unreachable_worker_and_bad_mail(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _migrate(tmp_path)

    async def engage() -> None:
        engine = _engine(tmp_path)
        try:
            await engine.policy.kill_switch.engage(member_id=MEMBER, reason="test", actor="test")
        finally:
            await engine.close()

    asyncio.run(engage())
    code, output = _cli(monkeypatch, tmp_path, transport=_cdp_down, mail=BrokenMail())
    assert code == 1
    assert "FAIL  caps" in output
    assert "kill switch ENGAGED" in output
    assert "fix: find out why it was engaged, then: snoozehire policy release" in output
    assert "the worker browser does not answer over CDP (ConnectError)" in output
    assert "imap login failed" in output
    # An exception's message (here: one quoting a password) never reaches the output.
    assert "hunter2" not in output
    assert "failed" in output.splitlines()[-1]


def test_cli_never_migrates_and_reports_the_schema(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    code, output = _cli(monkeypatch, tmp_path)
    assert code == 1
    assert "the database has no SnoozeHire tables yet" in output
    assert "fix: snoozehire store migrate" in output
    assert "skipped: the database schema is not current" in output

    async def revision() -> str | None:
        db = Database.for_sqlite_file(tmp_path / "snoozehire.db")
        try:
            return await current_revision(db)
        finally:
            await db.dispose()

    assert asyncio.run(revision()) is None


def test_install_browsers_runs_first_and_stops_on_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _migrate(tmp_path)
    calls: list[str] = []

    def install(code: int) -> Callable[[], int]:
        def run() -> int:
            calls.append("install")
            return code

        return run

    monkeypatch.setattr(checks, "install_chromium", install(0))
    code, output = _cli(monkeypatch, tmp_path, args=["--install-browsers"])
    assert (code, calls) == (0, ["install"]), output
    monkeypatch.setattr(checks, "install_chromium", install(3))
    code, output = _cli(monkeypatch, tmp_path, args=["--install-browsers"])
    assert code == 3
    assert "Installing Chromium failed" in output


def test_doctor_is_a_top_level_command(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SNOOZEHIRE_STRICT_CLI", "1")
    result = CliRunner().invoke(get_app(), ["doctor", "--help"])
    assert result.exit_code == 0, result.output
    assert "--install-browsers" in result.output


# --------------------------------------------------------------------------- checks


async def _run(
    engine: Engine,
    *,
    browser: BrowserProbe,
    toolchain: Callable[[], list[str] | None] = find_toolchain,
) -> dict[str, DoctorCheck]:
    try:
        await upgrade(engine.db)
        return _by_name(await Doctor(engine, MEMBER, browser=browser, toolchain=toolchain).run())
    finally:
        await engine.close()


async def test_laptop_browser_needs_chromium_and_a_profile(tmp_path: Path) -> None:
    laptop = BrowserSettings(mode=BrowserMode.PERSISTENT)
    missing = await _run(_engine(tmp_path, browser=laptop), browser=FakeChromium(None))
    assert missing["browser"].status is CheckStatus.FAIL
    assert missing["browser"].fix == "snoozehire doctor --install-browsers"

    chromium = tmp_path / "chromium"
    chromium.write_text("binary", encoding="utf-8")
    no_profile = await _run(_engine(tmp_path, browser=laptop), browser=FakeChromium(chromium))
    assert no_profile["browser"].status is CheckStatus.WARN
    assert "no browser profile yet" in no_profile["browser"].detail

    profile = default_profile_dir(tmp_path, MEMBER)
    profile.mkdir(parents=True)
    (profile / "Local State").write_text("{}", encoding="utf-8")
    ready = await _run(_engine(tmp_path, browser=laptop), browser=FakeChromium(chromium))
    assert ready["browser"].status is CheckStatus.OK
    assert str(profile) in ready["browser"].detail


async def test_public_cdp_url_is_refused_without_a_request(tmp_path: Path) -> None:
    def never(request: httpx.Request) -> httpx.Response:
        raise AssertionError(request.url)

    public = BrowserSettings(mode=BrowserMode.CDP, cdp_url="http://8.8.8.8:9222")
    results = await _run(
        _engine(tmp_path, browser=public),
        browser=LocalBrowserProbe(transport=httpx.MockTransport(never)),
    )
    assert results["browser"].status is CheckStatus.FAIL
    assert "not on an internal network" in results["browser"].detail


async def test_a_site_not_signed_in_is_a_warning_under_its_own_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Seen live: the optional Naukri sign-in check was reported as a failed "mail"
    check with the Gmail fix. Each site's sign-in is its own warning."""
    import snoozehire.app.console as console_module

    class Probe:
        def __init__(self, engine: object) -> None:
            del engine

        async def check(self, member_id: str | None, *, live: bool = True) -> list[object]:
            del member_id, live
            return [
                ConnectorHealth(name="store", ok=True, detail="database reachable"),
                ConnectorHealth(name="naukri", ok=False, detail="not signed in"),
                ConnectorHealth(name="mail", ok=True, detail="imap and smtp login ok"),
            ]

    monkeypatch.setattr(console_module, "EngineHealthProbe", Probe)
    results = await _run(
        _engine(tmp_path, mail=FakeMailConnector()),
        browser=LocalBrowserProbe(transport=httpx.MockTransport(_cdp_ok)),
    )
    assert results["naukri"].status is CheckStatus.WARN
    assert "Naukri step" in (results["naukri"].fix or "")
    assert results["mail"].status is CheckStatus.OK


async def test_pauses_and_missing_mail_and_latex_are_warnings(tmp_path: Path) -> None:
    engine = _engine(tmp_path, mail=None)
    await upgrade(engine.db)
    await engine.policy.pause(MEMBER, ModuleName.APPLY, PauseReason.MANUAL, "test", actor="test")
    results = await _run(
        engine,
        browser=LocalBrowserProbe(transport=httpx.MockTransport(_cdp_ok)),
        toolchain=lambda: None,
    )
    assert results["caps"].status is CheckStatus.WARN
    assert "apply (manual)" in results["caps"].detail
    assert results["mail"].status is CheckStatus.WARN
    assert results["latex"].status is CheckStatus.WARN
    assert checks.exit_code(list(results.values())) == 0  # warnings still pass


async def test_adapters_report_contract_and_r4_health(tmp_path: Path) -> None:
    adapters = default_adapters()
    engine = _engine(tmp_path, adapters=[*adapters, FutureAdapter(adapters[0])])  # type: ignore[list-item]
    await upgrade(engine.db)
    for _ in range(asha_config().caps.adapter_failures_before_pause):
        await engine.auto_pause.record_adapter_result(
            MEMBER, "greenhouse", ok=False, portal="greenhouse"
        )
    results = await _run(engine, browser=LocalBrowserProbe(transport=httpx.MockTransport(_cdp_ok)))
    assert results["adapter greenhouse"].status is CheckStatus.WARN
    assert "degraded" in results["adapter greenhouse"].detail
    assert results["adapter future"].status is CheckStatus.FAIL
    assert "contract 2.0" in results["adapter future"].detail
    assert results["adapter lever"].status is CheckStatus.OK


async def test_a_crashing_check_fails_alone_with_its_type_name(tmp_path: Path) -> None:
    class Exploding:
        async def cdp_browser(self, cdp_url: str) -> str:
            raise RuntimeError(LEAKY)

        async def chromium_executable(self) -> Path | None:
            raise RuntimeError(LEAKY)

    results = await _run(_engine(tmp_path), browser=Exploding())
    assert results["browser"].status is CheckStatus.FAIL
    assert "RuntimeError" in results["browser"].detail
    assert all(LEAKY not in r.detail for r in results.values())
    assert results["pdf"].status is CheckStatus.OK  # the other checks still ran


def test_text_report_lists_fixes_and_totals() -> None:
    lines = checks.render_text(
        [
            DoctorCheck("store", CheckStatus.OK, "connected"),
            DoctorCheck("caps", CheckStatus.FAIL, "kill switch ENGAGED", "release it"),
        ]
    )
    assert lines[0].startswith("ok    store")
    assert lines[1].startswith("FAIL  caps")
    assert lines[2].strip() == "fix: release it"
    assert lines[-1] == "1 ok, 0 warning(s), 1 failed"
