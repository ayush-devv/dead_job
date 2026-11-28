"""The ``snoozehire`` command (H8, ON7, IN1).

Module command groups are discovered automatically: any subpackage
``snoozehire.<pkg>`` that has a ``cli`` module exposing a :class:`typer.Typer` named
``app`` is added as ``snoozehire <pkg> ...``. A module can set

* ``COMMAND_NAME = "name"`` to choose a different group name, or
* ``COMMAND_NAME = None`` to merge its commands into the top level
  (for example ``snoozehire doctor``, ``snoozehire status``).

A module whose ``cli`` fails to import is skipped with a warning on stderr, so one broken
module never takes the whole CLI down. Set ``SNOOZEHIRE_STRICT_CLI=1`` (CI does) to turn
that into an error instead.

Owned by the Foundation agent (BUILD_BRIEF rule 1); modules only add their own
``snoozehire/<pkg>/cli.py``.
"""

from __future__ import annotations

import importlib
import importlib.util
import os
import pkgutil
import sys
from dataclasses import dataclass
from types import ModuleType
from typing import Annotated

import typer

import snoozehire

__all__ = [
    "STRICT_ENV",
    "CliDiscoveryError",
    "CommandGroup",
    "app",
    "discover_command_groups",
    "get_app",
    "main",
    "register_command_groups",
]

STRICT_ENV = "SNOOZEHIRE_STRICT_CLI"
"""Environment variable: ``1`` makes a broken module CLI an error instead of a warning."""

_SKIP = frozenset({"cli", "contracts"})


class CliDiscoveryError(RuntimeError):
    """A module CLI could not be loaded or registered (strict mode only)."""


@dataclass(frozen=True, slots=True)
class CommandGroup:
    """One discovered module command group."""

    package: str
    """The subpackage name, e.g. ``"store"``."""
    name: str | None
    """The command group name, or None to merge into the top level."""
    app: typer.Typer


def _version_callback(value: bool) -> None:
    if value:
        typer.echo(f"snoozehire {snoozehire.__version__}")
        raise typer.Exit


app = typer.Typer(
    name="snoozehire",
    help="SnoozeHire: get hired while you snooze. A truthful, safety-first job agent.",
    no_args_is_help=True,
    add_completion=False,
)


@app.callback()
def _root(
    version: Annotated[
        bool,
        typer.Option(
            "--version",
            "-V",
            help="Show the SnoozeHire version and exit.",
            callback=_version_callback,
            is_eager=True,
        ),
    ] = False,
) -> None:
    """SnoozeHire: get hired while you snooze. A truthful, safety-first job agent."""


def _strict_default() -> bool:
    return os.environ.get(STRICT_ENV, "").strip() == "1"


def _load_group(package: ModuleType, sub: str) -> CommandGroup | None:
    module_name = f"{package.__name__}.{sub}.cli"
    if importlib.util.find_spec(module_name) is None:
        return None
    module = importlib.import_module(module_name)
    sub_app = getattr(module, "app", None)
    if not isinstance(sub_app, typer.Typer):
        msg = f"{module_name} has no typer.Typer named 'app'"
        raise CliDiscoveryError(msg)
    name = getattr(module, "COMMAND_NAME", sub)
    if name is not None and not isinstance(name, str):
        msg = f"{module_name}.COMMAND_NAME must be a str or None"
        raise CliDiscoveryError(msg)
    return CommandGroup(package=sub, name=name, app=sub_app)


def discover_command_groups(
    package: ModuleType = snoozehire, *, strict: bool | None = None
) -> list[CommandGroup]:
    """Find every ``<package>.<sub>.cli`` module exposing ``app``, sorted by package name."""
    strict = _strict_default() if strict is None else strict
    groups: list[CommandGroup] = []
    for info in sorted(pkgutil.iter_modules(package.__path__), key=lambda i: i.name):
        if not info.ispkg or info.name in _SKIP or info.name.startswith("_"):
            continue
        try:
            group = _load_group(package, info.name)
        except Exception as exc:
            if strict:
                msg = f"cannot load commands from {package.__name__}.{info.name}.cli: {exc}"
                raise CliDiscoveryError(msg) from exc
            print(
                f"snoozehire: skipping commands from {package.__name__}.{info.name}.cli "
                f"({type(exc).__name__}: {exc})",
                file=sys.stderr,
            )
            continue
        if group is not None:
            groups.append(group)
    return groups


def register_command_groups(root: typer.Typer, groups: list[CommandGroup]) -> None:
    """Add ``groups`` to ``root``; two groups claiming the same name is an error."""
    seen: dict[str, str] = {}
    for group in groups:
        if group.name is None:
            root.add_typer(group.app)
            continue
        if group.name in seen:
            msg = (
                f"command group {group.name!r} is claimed by both "
                f"{seen[group.name]!r} and {group.package!r}"
            )
            raise CliDiscoveryError(msg)
        seen[group.name] = group.package
        root.add_typer(group.app, name=group.name)


_registered = False


def get_app() -> typer.Typer:
    """Return the root app with every discovered module group registered (once)."""
    global _registered
    if not _registered:
        register_command_groups(app, discover_command_groups())
        _registered = True
    return app


def main() -> None:
    """Console-script entry point: ``snoozehire``."""
    get_app()(prog_name="snoozehire")
