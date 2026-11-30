"""``snoozehire console serve`` and ``snoozehire console open`` (TM5, H8, E6).

``open`` signs the browser in with the per-install token without printing it, so the
token never lands in a terminal transcript or a model's context (SEC1).

In server mode with WhatsApp set up, ``serve`` also serves the WhatsApp webhook as its
own app on ``--webhook-port`` (the port Tailscale Funnel points at, ADR-0008): a Funnel
request can then never reach a console route. The webhook is never mounted on the
console app here.
"""

from __future__ import annotations

import asyncio
import dataclasses
import os
import socket
from collections.abc import Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Protocol

import typer

from snoozehire.contracts.config import RunMode

if TYPE_CHECKING:  # pragma: no cover
    from fastapi import FastAPI

__all__ = ["DEFAULT_WEBHOOK_PORT", "app", "console_running", "serve_apps"]

DEFAULT_WEBHOOK_PORT = 8767
"""Where ``console serve --server`` serves the WhatsApp webhook (deploy's Funnel target)."""

app = typer.Typer(name="console", help="The SnoozeHire web console.", no_args_is_help=True)

_LOCAL_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


@app.command()
def serve(
    host: Annotated[str, typer.Option(help="Address to bind.")] = "127.0.0.1",
    port: Annotated[int, typer.Option(help="Port to bind.")] = 8765,
    server: Annotated[
        bool, typer.Option("--server", help="Team-server mode behind tailscale serve.")
    ] = False,
    data_dir: Annotated[Path | None, typer.Option(help="SnoozeHire data directory.")] = None,
    novnc_url: Annotated[
        str | None, typer.Option(help="Per-member noVNC URL template with {member_id}.")
    ] = None,
    webhook_port: Annotated[
        int,
        typer.Option(help="Port of the WhatsApp webhook (server mode, Tailscale Funnel)."),
    ] = DEFAULT_WEBHOOK_PORT,
    live: Annotated[
        bool | None,
        typer.Option(
            "--live/--no-live",
            help="Let the browser reach real sites (sets SNOOZEHIRE_BROWSER_LIVE). "
            "Default: the environment variable, else test sites only.",
        ),
    ] = None,
    headless: Annotated[
        bool | None,
        typer.Option(
            "--headless/--headed",
            help="Run the engine's browser in the background, no window (sets "
            "SNOOZEHIRE_BROWSER_HEADLESS). The LinkedIn sign-in window stays visible. "
            "Default: the environment variable, else a visible window.",
        ),
    ] = None,
) -> None:
    """Serve the console and run the engine. Laptop mode only binds to localhost."""
    # Imported here: the browser package loads Playwright, and every CLI start imports this.
    from snoozehire.browser.settings import (
        HEADLESS_ENV,
        LIVE_ENV,
        headless_from_env,
        live_from_env,
    )

    from .wiring import ConsoleNotWired, build_deps, default_data_dir, make_settings

    mode = RunMode.SERVER if server else RunMode.LAPTOP
    if mode is RunMode.LAPTOP and host not in _LOCAL_HOSTS:
        typer.echo("Laptop mode binds to localhost only (use --server behind Tailscale).", err=True)
        raise typer.Exit(2)
    # The engine reads both switches from the environment (EngineSettings.from_env).
    if live is not None:
        os.environ[LIVE_ENV] = "1" if live else "0"
    if headless is not None:
        os.environ[HEADLESS_ENV] = "1" if headless else "0"
    try:
        real_sites = live_from_env(os.environ)
        background = headless_from_env(os.environ)
    except ValueError as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(2) from None
    settings = make_settings(
        data_dir or default_data_dir(), mode=mode, novnc_url_template=novnc_url
    )
    try:
        deps = build_deps(settings)
    except ConsoleNotWired as exc:
        typer.echo(f"Cannot start the console: {exc}", err=True)
        raise typer.Exit(2) from None

    import uvicorn

    from .app import create_app

    # ADR-0008: the webhook is its own app on its own port, never a console route.
    webhook = deps.whatsapp_webhook
    deps = dataclasses.replace(deps, whatsapp_webhook=None)
    console = create_app(deps, settings)
    typer.echo(f"SnoozeHire console on http://{host}:{port} ({mode.value} mode).")
    if real_sites:
        typer.echo("Browser: real sites allowed (live).")
    else:
        typer.echo("Browser: test sites only. Restart with --live to apply on real sites.")
    if background:
        typer.echo("Browser: runs in the background (headless); the sign-in window stays visible.")
    if mode is RunMode.LAPTOP:
        typer.echo("Sign in with: snoozehire console open")
    if mode is RunMode.SERVER and webhook is not None:
        from snoozehire.notify.whatsapp_webhook import WEBHOOK_PATH, create_webhook_app

        typer.echo(f"WhatsApp webhook on http://{host}:{webhook_port}{WEBHOOK_PATH}.")
        serve_apps([(console, port), (create_webhook_app(webhook), webhook_port)], host=host)
        return
    # proxy_headers stays off: the trusted-proxy check needs the real TCP peer (ADR-0007).
    # The log config redacts ?token= so the sign-in link never reaches the logs (SEC1).
    uvicorn.run(
        console,
        host=host,
        port=port,
        proxy_headers=False,
        server_header=False,
        log_config=uvicorn_log_config(),
    )


class _Server(Protocol):
    should_exit: bool

    async def serve(self) -> None: ...


def serve_apps(apps: Sequence[tuple[FastAPI, int]], *, host: str) -> None:
    """Serve several ASGI apps on their own ports in one process until one stops (a
    signal stops them all), with the console's uvicorn settings."""
    import uvicorn

    servers = [
        uvicorn.Server(
            uvicorn.Config(
                app,
                host=host,
                port=port,
                proxy_headers=False,
                server_header=False,
                log_config=uvicorn_log_config(),
            )
        )
        for app, port in apps
    ]
    asyncio.run(serve_together(servers))


async def serve_together(servers: Sequence[_Server]) -> None:
    """Run every server; when one stops (a signal reaches only the last one installed),
    tell the others to stop too, and wait for all of them."""
    tasks = [asyncio.ensure_future(server.serve()) for server in servers]
    try:
        await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
    finally:
        for server in servers:
            server.should_exit = True
        await asyncio.gather(*tasks)


def uvicorn_log_config() -> dict[str, object]:
    """uvicorn's default logging config with :class:`RedactTokenFilter` on every handler."""
    import copy

    from uvicorn.config import LOGGING_CONFIG

    config: dict[str, object] = copy.deepcopy(LOGGING_CONFIG)
    config["filters"] = {"redact_tokens": {"()": "snoozehire.console.logs.RedactTokenFilter"}}
    handlers = config.get("handlers")
    if isinstance(handlers, dict):
        for handler in handlers.values():  # pyright: ignore[reportUnknownVariableType]
            if isinstance(handler, dict):
                handler["filters"] = ["redact_tokens"]
    return config


def console_running(port: int, *, timeout: float = 0.5) -> bool:
    """Whether something accepts connections on the laptop console's port."""
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=timeout):
            return True
    except OSError:
        return False


@app.command("open")
def open_console(
    port: Annotated[int, typer.Option(help="Port the console listens on.")] = 8765,
    data_dir: Annotated[Path | None, typer.Option(help="SnoozeHire data directory.")] = None,
) -> None:
    """Open the laptop console in your browser, already signed in."""
    import webbrowser

    from .settings import load_or_create_secret
    from .wiring import default_data_dir, token_path

    if not console_running(port):
        # The engine runs inside `console serve`; opening a dead page helps nobody.
        typer.echo(
            f"The console is not running on port {port}. Start it in another terminal "
            "and leave that terminal open (it also runs the engine):\n"
            "  snoozehire console serve          # test sites only\n"
            "  snoozehire console serve --live   # real sites",
            err=True,
        )
        raise typer.Exit(1)
    path = token_path(data_dir or default_data_dir())
    token = load_or_create_secret(path).get_secret_value()
    if webbrowser.open(f"http://127.0.0.1:{port}/auth?token={token}"):
        typer.echo("Opened the SnoozeHire console in your browser.")
        return
    typer.echo(
        f"Could not open a browser. Go to http://127.0.0.1:{port}/login and paste the token "
        f"stored in {path}."
    )
