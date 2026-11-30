"""``snoozehire console serve`` and ``snoozehire console open`` (TM5, H8, SEC1)."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi import FastAPI
from typer.testing import CliRunner

from snoozehire.browser.settings import HEADLESS_ENV, LIVE_ENV
from snoozehire.cli import get_app
from snoozehire.console import cli as console_cli
from snoozehire.console import wiring
from snoozehire.console.logs import RedactTokenFilter, redact
from snoozehire.console.settings import ConsoleSettings
from snoozehire.contracts.config import RunMode
from tests.console.conftest import Env

runner = CliRunner()


@pytest.fixture(autouse=True)
def _clear_factory(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    wiring.set_deps_factory(None)
    # Hermetic: never fall back to the engine's real composition root here.
    monkeypatch.setattr(wiring, "_default_factory", lambda: None)
    yield
    wiring.set_deps_factory(None)


def test_console_group_is_discovered() -> None:
    result = runner.invoke(get_app(), ["console", "--help"])
    assert result.exit_code == 0
    assert "serve" in result.output
    assert "open" in result.output


def test_serve_without_wiring_explains(tmp_path: Path) -> None:
    result = runner.invoke(console_cli.app, ["serve", "--data-dir", str(tmp_path)])
    assert result.exit_code == 2
    assert "not wired" in result.output


def test_serve_refuses_public_bind_on_laptop(tmp_path: Path) -> None:
    result = runner.invoke(
        console_cli.app,
        ["serve", "--host", "0.0.0.0", "--data-dir", str(tmp_path)],  # noqa: S104
    )
    assert result.exit_code == 2
    assert "localhost only" in result.output


def test_serve_builds_app_and_runs_uvicorn(
    tmp_path: Path, env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[ConsoleSettings] = []

    def factory(settings: ConsoleSettings) -> object:
        seen.append(settings)
        return env.deps

    calls: list[tuple[object, dict[str, object]]] = []

    def fake_run(app: object, **kwargs: object) -> None:
        calls.append((app, kwargs))

    import uvicorn

    monkeypatch.setattr(uvicorn, "run", fake_run)
    wiring.set_deps_factory(factory)  # pyright: ignore[reportArgumentType]
    result = runner.invoke(
        console_cli.app, ["serve", "--data-dir", str(tmp_path), "--port", "8799"]
    )
    assert result.exit_code == 0, result.output
    app, kwargs = calls[0]
    assert isinstance(app, FastAPI)
    log_config = kwargs.pop("log_config")
    assert kwargs == {
        "host": "127.0.0.1",
        "port": 8799,
        "proxy_headers": False,
        "server_header": False,
    }
    assert log_config == console_cli.uvicorn_log_config()
    assert seen[0].mode is RunMode.LAPTOP
    token = wiring.token_path(tmp_path).read_text(encoding="utf-8")
    assert token
    assert token not in result.output
    assert "snoozehire console open" in result.output


def test_serve_server_mode_has_no_laptop_token(
    tmp_path: Path, env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    import uvicorn

    monkeypatch.setattr(uvicorn, "run", lambda app, **kwargs: None)  # pyright: ignore[reportUnknownLambdaType, reportUnknownArgumentType]
    wiring.set_deps_factory(lambda settings: env.deps)
    result = runner.invoke(
        console_cli.app,
        [
            "serve",
            "--server",
            "--data-dir",
            str(tmp_path),
            "--novnc-url",
            "https://snoozehire.example.ts.net:6080/vnc.html?path={member_id}",
        ],
    )
    assert result.exit_code == 0, result.output
    assert not wiring.token_path(tmp_path).exists()
    assert wiring.session_secret_path(tmp_path).exists()


def _console_up(monkeypatch: pytest.MonkeyPatch, *, up: bool = True) -> None:
    monkeypatch.setattr(console_cli, "console_running", lambda port, **kwargs: up)  # pyright: ignore[reportUnknownLambdaType, reportUnknownArgumentType]


def test_open_signs_in_without_printing_token(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import webbrowser

    _console_up(monkeypatch)
    opened: list[str] = []
    monkeypatch.setattr(webbrowser, "open", lambda url: opened.append(url) or True)  # pyright: ignore[reportUnknownLambdaType, reportUnknownArgumentType, reportUnknownMemberType]
    result = runner.invoke(console_cli.app, ["open", "--data-dir", str(tmp_path), "--port", "8799"])
    assert result.exit_code == 0
    token = wiring.token_path(tmp_path).read_text(encoding="utf-8")
    assert opened == [f"http://127.0.0.1:8799/auth?token={token}"]
    assert token not in result.output


def test_open_without_browser_points_to_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import webbrowser

    _console_up(monkeypatch)
    monkeypatch.setattr(webbrowser, "open", lambda url: False)  # pyright: ignore[reportUnknownLambdaType, reportUnknownArgumentType]
    result = runner.invoke(console_cli.app, ["open", "--data-dir", str(tmp_path)])
    token = wiring.token_path(tmp_path).read_text(encoding="utf-8")
    assert "Could not open a browser" in result.output
    assert token not in result.output


def test_open_when_the_console_is_not_running_says_how_to_start_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import webbrowser

    _console_up(monkeypatch, up=False)
    opened: list[str] = []
    monkeypatch.setattr(webbrowser, "open", lambda url: opened.append(url) or True)  # pyright: ignore[reportUnknownLambdaType, reportUnknownArgumentType, reportUnknownMemberType]
    result = runner.invoke(console_cli.app, ["open", "--data-dir", str(tmp_path)])
    assert result.exit_code == 1
    assert "not running" in result.output
    assert "snoozehire console serve --live" in result.output
    assert opened == []
    assert not wiring.token_path(tmp_path).exists()


def test_console_running_checks_the_loopback_port() -> None:
    import socket

    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        port = listener.getsockname()[1]
        assert console_cli.console_running(port)
    assert not console_cli.console_running(port)


def _serve(
    tmp_path: Path, env: Env, monkeypatch: pytest.MonkeyPatch, *args: str
) -> tuple[int, str]:
    import uvicorn

    monkeypatch.setattr(uvicorn, "run", lambda app, **kwargs: None)  # pyright: ignore[reportUnknownLambdaType, reportUnknownArgumentType]
    wiring.set_deps_factory(lambda settings: env.deps)
    result = runner.invoke(console_cli.app, ["serve", "--data-dir", str(tmp_path), *args])
    return result.exit_code, result.output


def test_serve_live_flag_turns_on_real_sites(
    tmp_path: Path, env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    import os

    monkeypatch.setenv(LIVE_ENV, "0")  # restored after the test
    code, output = _serve(tmp_path, env, monkeypatch, "--live")
    assert code == 0, output
    assert os.environ[LIVE_ENV] == "1"
    assert "real sites allowed" in output


def test_serve_without_the_flag_stays_on_test_sites(
    tmp_path: Path, env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    import os

    monkeypatch.delenv(LIVE_ENV, raising=False)
    code, output = _serve(tmp_path, env, monkeypatch)
    assert code == 0, output
    assert LIVE_ENV not in os.environ
    assert "test sites only" in output


def test_serve_headless_flag_runs_the_browser_in_the_background(
    tmp_path: Path, env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    import os

    monkeypatch.setenv(HEADLESS_ENV, "0")  # restored after the test
    code, output = _serve(tmp_path, env, monkeypatch, "--headless")
    assert code == 0, output
    assert os.environ[HEADLESS_ENV] == "1"
    assert "runs in the background" in output
    code, output = _serve(tmp_path, env, monkeypatch, "--headed")
    assert code == 0, output
    assert os.environ[HEADLESS_ENV] == "0"
    assert "background" not in output


def test_serve_refuses_an_unclear_live_value(
    tmp_path: Path, env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(LIVE_ENV, "maybe")
    code, output = _serve(tmp_path, env, monkeypatch)
    assert code == 2
    assert LIVE_ENV in output


def test_default_data_dir_env_override(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(wiring.DATA_DIR_ENV, str(tmp_path))
    assert wiring.default_data_dir() == tmp_path
    monkeypatch.delenv(wiring.DATA_DIR_ENV)
    assert wiring.default_data_dir().name.lower() == "snoozehire"


def test_uvicorn_log_config_redacts_sign_in_token() -> None:
    config = console_cli.uvicorn_log_config()
    filters = config["filters"]
    assert isinstance(filters, dict)
    assert "redact_tokens" in filters
    handlers = config["handlers"]
    assert isinstance(handlers, dict)
    for handler in handlers.values():  # pyright: ignore[reportUnknownVariableType]
        assert isinstance(handler, dict)
        assert handler["filters"] == ["redact_tokens"]


def test_redact_filter_rewrites_access_log_records() -> None:
    record = logging.LogRecord(
        "uvicorn.access",
        logging.INFO,
        __file__,
        1,
        '%s - "%s %s HTTP/%s" %d',
        ("127.0.0.1:50000", "GET", "/auth?token=SECRET-TOKEN-123&x=1", "1.1", 303),
        None,
    )
    assert RedactTokenFilter().filter(record)
    message = record.getMessage()
    assert "SECRET-TOKEN-123" not in message
    assert "/auth?token=[redacted]&x=1" in message
    assert redact("/login?next=/sheet") == "/login?next=/sheet"
    assert redact("csrf_token=abc") == "csrf_token=[redacted]"


class _FakeServer:
    """Stands in for ``uvicorn.Server``, which also polls ``should_exit`` in a loop."""

    def __init__(self, *, stops_at_once: bool = False) -> None:
        self.should_exit = stops_at_once
        self.served = False

    async def serve(self) -> None:
        self.served = True
        while not self.should_exit:  # noqa: ASYNC110 - uvicorn's own main loop polls
            await asyncio.sleep(0)


async def test_serve_together_stops_every_server_when_one_stops() -> None:
    """``console serve --server``: a signal reaches one uvicorn server; the webhook and
    the console must both stop (ADR-0008)."""
    console, webhook = _FakeServer(), _FakeServer(stops_at_once=True)
    await asyncio.wait_for(console_cli.serve_together([console, webhook]), timeout=5)
    assert console.served
    assert webhook.served
    assert console.should_exit
