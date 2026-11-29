"""Load and validate the per-member YAML config with clear errors (G1, G2).

The YAML dialect is deliberately close to YAML 1.2, so common config values do what a
person expects:

* only ``true``/``false`` are booleans (``NO`` stays the ISO code of Norway, ``on`` and
  ``yes`` stay strings);
* ``22:00`` stays the string ``"22:00"`` (YAML 1.1 would read it as the number 1320);
* a key written twice is an error instead of silently keeping the last value.

Every problem is reported as ``<file>: <dotted.path>: <message>`` in
:attr:`ConfigError.issues`.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from datetime import date, datetime, time
from enum import Enum
from pathlib import Path
from typing import Any, cast

import yaml
from pydantic import ValidationError
from pydantic_core import ErrorDetails

from snoozehire.contracts.config import SnoozeHireConfig
from snoozehire.contracts.errors import ConfigError

__all__ = ["dump_config", "format_issues", "load_config", "parse_config_text", "validate_config"]

_BOOL = "tag:yaml.org,2002:bool"
_INT = "tag:yaml.org,2002:int"
_FLOAT = "tag:yaml.org,2002:float"


class _ConfigLoader(yaml.SafeLoader):
    """SafeLoader with YAML-1.2-style scalars and duplicate-key detection."""

    def construct_mapping(self, node: yaml.MappingNode, deep: bool = False) -> dict[Any, Any]:
        seen: dict[object, int] = {}
        for key_node, _value in node.value:
            key = self.construct_object(key_node, deep=True)  # pyright: ignore[reportUnknownMemberType]
            line = key_node.start_mark.line + 1
            if key in seen:
                msg = f"line {line}: key {key!r} appears twice (first on line {seen[key]})"
                raise yaml.constructor.ConstructorError(None, None, msg, key_node.start_mark)
            seen[key] = line
        return super().construct_mapping(node, deep=deep)


_ConfigLoader.yaml_implicit_resolvers = {
    first: [(tag, rx) for tag, rx in resolvers if tag not in {_BOOL, _INT, _FLOAT}]
    for first, resolvers in yaml.SafeLoader.yaml_implicit_resolvers.items()
}
_ConfigLoader.add_implicit_resolver(  # pyright: ignore[reportUnknownMemberType]
    _BOOL, re.compile(r"^(?:true|True|TRUE|false|False|FALSE)$"), list("tTfF")
)
_ConfigLoader.add_implicit_resolver(  # pyright: ignore[reportUnknownMemberType]
    _INT, re.compile(r"^[-+]?(?:0|[1-9][0-9_]*)$"), list("-+0123456789")
)
_ConfigLoader.add_implicit_resolver(  # pyright: ignore[reportUnknownMemberType]
    _FLOAT,
    re.compile(
        r"^[-+]?(?:[0-9][0-9_]*)?\.[0-9_]+(?:[eE][-+]?[0-9]+)?$"
        r"|^[-+]?[0-9][0-9_]*[eE][-+]?[0-9]+$"
        r"|^[-+]?\.(?:inf|Inf|INF)$|^\.(?:nan|NaN|NAN)$"
    ),
    list("-+0123456789."),
)


def _loc(error: ErrorDetails) -> str:
    parts = [str(p) for p in error["loc"]]
    return ".".join(parts) if parts else "(top level)"


def _message(error: ErrorDetails) -> str:
    if error["type"] == "extra_forbidden":
        return "unknown key (check the spelling; see docs/user/config reference)"
    text = error["msg"]
    value = error.get("input")
    if isinstance(value, str | int | float | bool) and len(repr(value)) <= 80:
        text = f"{text} (got {value!r})"
    return text


def format_issues(exc: ValidationError, source: str) -> list[str]:
    """Turn a pydantic error into one readable line per problem (G2)."""
    return [f"{source}: {_loc(e)}: {_message(e)}" for e in exc.errors()]


def validate_config(
    data: Mapping[str, object], *, source: str = "config", member_id: str | None = None
) -> SnoozeHireConfig:
    """Validate parsed config data. ``member_id`` fills a missing ``member_id`` and must
    match one that is present (TM2)."""
    values = dict(data)
    if member_id is not None:
        present = values.get("member_id")
        if present is None:
            values["member_id"] = member_id
        elif present != member_id:
            msg = f"{source} belongs to member {present!r}, not {member_id!r}"
            raise ConfigError(msg, [f"{source}: member_id: {msg}"])
    try:
        return SnoozeHireConfig.model_validate(values)
    except ValidationError as exc:
        issues = format_issues(exc, source)
        noun = "problem" if len(issues) == 1 else "problems"
        raise ConfigError(f"{source} has {len(issues)} {noun}", issues) from exc


def parse_config_text(
    text: str, *, source: str = "config", member_id: str | None = None
) -> SnoozeHireConfig:
    """Parse YAML text into a validated config. An empty document gives the defaults."""
    try:
        data: object = yaml.load(text, Loader=_ConfigLoader)  # noqa: S506 - SafeLoader subclass
    except yaml.YAMLError as exc:
        mark = getattr(exc, "problem_mark", None)
        where = f"line {mark.line + 1}, column {mark.column + 1}: " if mark is not None else ""
        problem = getattr(exc, "problem", None) or str(exc)
        issue = f"{source}: {where}{problem}"
        raise ConfigError(f"{source} is not valid YAML", [issue]) from exc
    if data is None:
        data = {}
    if not isinstance(data, dict):
        msg = f"{source} must be a mapping of settings at the top level"
        raise ConfigError(msg, [f"{source}: (top level): expected key: value pairs"])
    return validate_config(cast("dict[str, object]", data), source=source, member_id=member_id)


def load_config(path: Path, *, member_id: str | None = None) -> SnoozeHireConfig:
    """Load and validate the config file at ``path`` (G1, G2)."""
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError as exc:
        msg = f"config file not found: {path}"
        raise ConfigError(msg, [msg]) from exc
    except (OSError, UnicodeDecodeError) as exc:
        msg = f"cannot read config file {path}: {exc}"
        raise ConfigError(msg, [msg]) from exc
    return parse_config_text(text, source=path.name, member_id=member_id)


def _yaml_ready(value: object) -> object:
    """Convert a python-mode dump to plain YAML scalars; times become ``HH:MM``."""
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, time):
        return value.strftime("%H:%M")
    if isinstance(value, datetime | date):
        return value.isoformat()
    if isinstance(value, Path):
        return value.as_posix()
    if isinstance(value, dict):
        items = cast("dict[object, object]", value).items()
        return {str(_yaml_ready(k)): _yaml_ready(v) for k, v in items}
    if isinstance(value, list | tuple | set | frozenset):
        return [_yaml_ready(v) for v in cast("list[object]", list(value))]  # pyright: ignore[reportUnknownArgumentType]
    return value


def dump_config(config: SnoozeHireConfig, *, exclude_defaults: bool = False) -> str:
    """Render ``config`` as YAML that :func:`parse_config_text` reads back unchanged."""
    data = _yaml_ready(config.model_dump(mode="python", exclude_defaults=exclude_defaults))
    text: str = yaml.safe_dump(data, sort_keys=False, allow_unicode=True)  # pyright: ignore[reportUnknownMemberType]
    return text
