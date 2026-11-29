"""Find the shared skills: playbooks, tailoring rules, rubrics, outreach style (ADR-0001,
ADR-0003, ADR-0011).

Skills live flat as ``skills/<name>/SKILL.md`` (the driver copies in only the ones a
step names, by name). They are found, in order, at ``$SNOOZEHIRE_SKILLS_DIR`` (the
engine image sets ``/opt/snoozehire/skills``), inside the installed package
(``snoozehire/_skills``, when the wheel bundles them), or in a source checkout.
"""

from __future__ import annotations

import os
import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import cast

import yaml

from snoozehire.contracts.jobs import PortalKind

__all__ = [
    "SKILLS_ENV",
    "SKILL_NAME",
    "UNKNOWN_PLAYBOOK",
    "Skill",
    "list_skills",
    "parse_frontmatter",
    "playbook_for",
    "playbook_name",
    "skills_root",
]

SKILLS_ENV = "SNOOZEHIRE_SKILLS_DIR"
SKILL_NAME = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
"""Skill names the driver accepts (one path segment)."""
UNKNOWN_PLAYBOOK = "playbook-unknown"

_FRONTMATTER = re.compile(r"\A---\r?\n(.*?)\r?\n---\r?\n", re.DOTALL)


@dataclass(frozen=True, slots=True)
class Skill:
    """One skill folder."""

    name: str
    description: str
    path: Path


def skills_root(environ: Mapping[str, str] | None = None) -> Path | None:
    """The skills folder, or None when none can be found."""
    env = os.environ if environ is None else environ
    override = env.get(SKILLS_ENV)
    if override:
        path = Path(override).expanduser()
        return path if path.is_dir() else None
    here = Path(__file__).resolve()
    for candidate in (here.parents[1] / "_skills", here.parents[4] / "skills"):
        if candidate.is_dir():
            return candidate
    return None


def parse_frontmatter(text: str) -> dict[str, str]:
    """The YAML front matter of a SKILL.md as strings (empty when there is none)."""
    match = _FRONTMATTER.match(text)
    if match is None:
        return {}
    data = yaml.safe_load(match.group(1))
    if not isinstance(data, dict):
        return {}
    items = cast("dict[object, object]", data)
    return {str(k): str(v) for k, v in items.items() if v is not None}


def list_skills(root: Path) -> list[Skill]:
    """Every ``<root>/<name>/SKILL.md``, sorted by name."""
    skills: list[Skill] = []
    for folder in sorted(p for p in root.iterdir() if p.is_dir()):
        file = folder / "SKILL.md"
        if not file.is_file():
            continue
        meta = parse_frontmatter(file.read_text(encoding="utf-8"))
        skills.append(Skill(meta.get("name", folder.name), meta.get("description", ""), folder))
    return skills


def playbook_name(portal: PortalKind) -> str:
    """The playbook skill name for ``portal``, e.g. ``playbook-greenhouse``."""
    return f"playbook-{portal.value}"


def playbook_for(portal: PortalKind, root: Path | None = None) -> str | None:
    """The playbook to load for ``portal``: its own, else the unknown-portal one."""
    base = root if root is not None else skills_root()
    if base is None:
        return None
    for name in (playbook_name(portal), UNKNOWN_PLAYBOOK):
        if (base / name / "SKILL.md").is_file():
            return name
    return None
