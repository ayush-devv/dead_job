"""``snoozehire config ...``: create, validate, show the config and suggest page counts
(G1, G2, A2)."""

from __future__ import annotations

from pathlib import Path
from typing import Annotated

import typer

from snoozehire.contracts.config import RunMode, SnoozeHireConfig
from snoozehire.contracts.errors import ConfigError

from .loader import dump_config, load_config
from .pages import pages_for, suggest_pages
from .paths import default_data_dir
from .provider import FileConfigProvider

__all__ = ["app"]

app = typer.Typer(help="Create, validate and inspect the configuration (G1, G2, A2).")

DataDir = Annotated[
    Path | None,
    typer.Option("--data-dir", envvar="SNOOZEHIRE_DATA_DIR", help="SnoozeHire data directory."),
]
Mode = Annotated[RunMode, typer.Option("--mode", help="laptop or server layout.")]
Member = Annotated[str, typer.Option("--member", "-m", help="Member ID.")]
ConfigFile = Annotated[
    Path | None, typer.Argument(help="Config file (default: the member's config).")
]


def _path(file: Path | None, data_dir: Path | None, mode: RunMode, member: str) -> Path:
    if file is not None:
        return file
    return FileConfigProvider(data_dir or default_data_dir(), mode=mode).path_for(member)


def _load(path: Path, member: str) -> SnoozeHireConfig:
    try:
        return load_config(path, member_id=member)
    except ConfigError as exc:
        typer.echo(f"error: {exc.message}", err=True)
        for issue in exc.issues:
            typer.echo(f"  - {issue}", err=True)
        raise typer.Exit(code=1) from None


@app.command()
def path(data_dir: DataDir = None, mode: Mode = RunMode.LAPTOP, member: Member = "local") -> None:
    """Print where the member's config file lives."""
    typer.echo(str(_path(None, data_dir, mode, member)))


@app.command()
def init(
    file: ConfigFile = None,
    data_dir: DataDir = None,
    mode: Mode = RunMode.LAPTOP,
    member: Member = "local",
    force: Annotated[bool, typer.Option("--force", help="Overwrite an existing file.")] = False,
) -> None:
    """Write a config file with the safe defaults."""
    target = _path(file, data_dir, mode, member)
    if target.exists() and not force:
        typer.echo(f"error: {target} already exists (use --force to overwrite)", err=True)
        raise typer.Exit(code=1)
    target.parent.mkdir(parents=True, exist_ok=True)
    header = (
        "# SnoozeHire configuration (G1). Validated on load; changes apply on the next run.\n"
        "# Times are HH:MM in the given time zone. See docs/user for every option.\n"
    )
    target.write_text(header + dump_config(SnoozeHireConfig(member_id=member)), encoding="utf-8")
    typer.echo(f"wrote {target}")


@app.command()
def validate(
    file: ConfigFile = None,
    data_dir: DataDir = None,
    mode: Mode = RunMode.LAPTOP,
    member: Member = "local",
) -> None:
    """Check the config and list every problem with its location (G2)."""
    target = _path(file, data_dir, mode, member)
    _load(target, member)
    typer.echo(f"{target}: ok")


@app.command()
def show(
    file: ConfigFile = None,
    data_dir: DataDir = None,
    mode: Mode = RunMode.LAPTOP,
    member: Member = "local",
) -> None:
    """Print the effective config, defaults included."""
    target = _path(file, data_dir, mode, member)
    config = _load(target, member) if target.exists() else SnoozeHireConfig(member_id=member)
    typer.echo(dump_config(config), nl=False)


@app.command()
def pages(
    file: ConfigFile = None,
    data_dir: DataDir = None,
    mode: Mode = RunMode.LAPTOP,
    member: Member = "local",
) -> None:
    """Suggest result pages per search from the daily cap (A2)."""
    target = _path(file, data_dir, mode, member)
    config = _load(target, member) if target.exists() else SnoozeHireConfig(member_id=member)
    typer.echo(suggest_pages(config).explain())
    for search in config.searches:
        mark = "" if search.pages is None else " (set in config)"
        state = "" if search.enabled else " [disabled]"
        typer.echo(f"  {search.name}: {pages_for(config, search)} page(s){mark}{state}")
