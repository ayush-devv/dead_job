"""``snoozehire console serve`` and ``snoozehire console open`` (TM5, H8).

``open`` signs the browser in with the per-install token without printing it, so the
token never lands in a terminal transcript or a model's context (SEC1).
"""

from __future__ import annotations

from pathlib import Path
from typing import Annotated

import typer

from snoozehire.contracts.config import RunMode

__all__ = ["app"]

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
) -> None:
    """Serve the console. Laptop mode only binds to localhost."""
    from .wiring import ConsoleNotWired, build_deps, default_data_dir, make_settings

    mode = RunMode.SERVER if server else RunMode.LAPTOP
    if mode is RunMode.LAPTOP and host not in _LOCAL_HOSTS:
        typer.echo("Laptop mode binds to localhost only (use --server behind Tailscale).", err=True)
        raise typer.Exit(2)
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

    typer.echo(f"SnoozeHire console on http://{host}:{port} ({mode.value} mode).")
    if mode is RunMode.LAPTOP:
        typer.echo("Sign in with: snoozehire console open")
    # proxy_headers stays off: the trusted-proxy check needs the real TCP peer (ADR-0007).
    # The log config redacts ?token= so the sign-in link never reaches the logs (SEC1).
    uvicorn.run(
        create_app(deps, settings),
        host=host,
        port=port,
        proxy_headers=False,
        server_header=False,
        log_config=uvicorn_log_config(),
    )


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


@app.command("open")
def open_console(
    port: Annotated[int, typer.Option(help="Port the console listens on.")] = 8765,
    data_dir: Annotated[Path | None, typer.Option(help="SnoozeHire data directory.")] = None,
) -> None:
    """Open the laptop console in your browser, already signed in."""
    import webbrowser

    from .settings import load_or_create_secret
    from .wiring import default_data_dir, token_path

    path = token_path(data_dir or default_data_dir())
    token = load_or_create_secret(path).get_secret_value()
    if webbrowser.open(f"http://127.0.0.1:{port}/auth?token={token}"):
        typer.echo("Opened the SnoozeHire console in your browser.")
        return
    typer.echo(
        f"Could not open a browser. Go to http://127.0.0.1:{port}/login and paste the token "
        f"stored in {path}."
    )
