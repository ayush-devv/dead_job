"""Hatch build hook: bundle the repo's ``skills/`` folder into the wheel (ADR-0011).

In a checkout the skills sit next to ``engine/`` (``../skills``); the sdist carries them
at its own root (``skills/``, see ``[tool.hatch.build.targets.sdist.force-include]``).
A static wheel force-include can name only one of the two, and ``../skills`` does not
exist inside an unpacked sdist, so every wheel built from the sdist (``uv build``, a
source install) failed. This hook takes whichever exists.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from hatchling.builders.hooks.plugin.interface import BuildHookInterface

SKILLS_TARGET = "snoozehire/_skills"


class SkillsBuildHook(BuildHookInterface):  # pyright: ignore[reportMissingTypeArgument]
    """Force-include the skills folder from the sdist root or the checkout."""

    def initialize(self, version: str, build_data: dict[str, Any]) -> None:
        # An editable install (uv sync) reads the checkout's skills/ in place.
        if self.target_name != "wheel" or version == "editable":
            return
        root = Path(self.root)
        for candidate in (root / "skills", root.parent / "skills"):
            if (candidate / "README.md").is_file():
                build_data["force_include"][str(candidate)] = SKILLS_TARGET
                return
        msg = f"skills/ not found in {root} or next to it; the wheel needs the playbooks"
        raise FileNotFoundError(msg)
