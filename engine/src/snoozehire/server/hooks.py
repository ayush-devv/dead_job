"""Defence-in-depth ``PreToolUse`` hook for the laptop plugin (S3, S5, SEC1, X6).

The real guarantees are in the engine: every side effect is an engine tool that checks
policy in code (ADR-0001 design rule 2), and hooks can be bypassed. This hook is a
second layer for the member's own interactive Claude Code session, kept deliberately
narrow so it never gets in the way of unrelated work:

* no permission-bypass flags, ever (S5);
* no reading SnoozeHire's secrets out of the OS keychain (SEC1);
* no direct access to SnoozeHire's data directory (database, evidence, configs): use
  ``snoozehire`` commands or engine tools instead (TM2, PR-6);
* no edits to the installed plugin or skills: changes arrive only as reviewed diffs
  (X6, ADR-0007 control 4).

Input is the hook JSON on stdin; a denial is printed as the documented
``hookSpecificOutput`` object. Malformed input is allowed (fail open) with a warning,
because this layer must never break the member's session.
"""

from __future__ import annotations

import json
import os
import re
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TextIO, cast

import platformdirs

__all__ = ["HookDecision", "evaluate_pre_tool_use", "protected_data_dirs", "run_pre_tool_use"]

_BYPASS = re.compile(
    r"--dangerously-skip-permissions|--allow-dangerously-skip-permissions|bypassPermissions",
    re.IGNORECASE,
)
_SECRET_READ = re.compile(
    r"security\s+find-(generic|internet)-password|secret-tool\s+lookup|keyring\s+get"
    r"|cmdkey\b|Get-StoredCredential|CredRead",
    re.IGNORECASE,
)
_SQLITE = re.compile(r"\bsqlite3?\b.*snoozehire\.db", re.IGNORECASE)
_PATH_KEYS = ("file_path", "path", "notebook_path")
_FILE_TOOLS = frozenset({"Read", "Edit", "Write", "MultiEdit", "NotebookEdit", "Grep", "Glob"})
_WRITE_TOOLS = frozenset({"Edit", "Write", "MultiEdit", "NotebookEdit"})


@dataclass(frozen=True, slots=True)
class HookDecision:
    """Allow, or deny with a reason shown to Claude."""

    allow: bool
    reason: str = ""

    def output(self) -> dict[str, object] | None:
        """The hook's stdout JSON, or None to allow silently."""
        if self.allow:
            return None
        return {
            "hookSpecificOutput": {
                "hookEventName": "PreToolUse",
                "permissionDecision": "deny",
                "permissionDecisionReason": f"SnoozeHire guard: {self.reason}",
            }
        }


def protected_data_dirs(environ: Mapping[str, str] | None = None) -> list[Path]:
    """SnoozeHire's data directory: ``$SNOOZEHIRE_DATA_DIR`` and the per-OS default."""
    env = os.environ if environ is None else environ
    dirs = [platformdirs.user_data_path("snoozehire", appauthor=False)]
    override = env.get("SNOOZEHIRE_DATA_DIR")
    if override:
        dirs.append(Path(override).expanduser())
    return dirs


def _norm(path: Path) -> str:
    text = str(path.expanduser().resolve(strict=False))
    return text.lower() if sys.platform in {"darwin", "win32"} else text


def _inside(path: Path, roots: Sequence[Path]) -> bool:
    target = _norm(path)
    for root in roots:
        base = _norm(root)
        if target == base or target.startswith(base.rstrip("/\\") + os.sep):
            return True
    return False


def _paths(tool_input: Mapping[str, object], cwd: Path | None) -> list[Path]:
    found: list[Path] = []
    for key in _PATH_KEYS:
        value = tool_input.get(key)
        if isinstance(value, str) and value:
            path = Path(value).expanduser()
            if not path.is_absolute() and cwd is not None:
                path = cwd / path
            found.append(path)
    return found


def _check_bash(command: str, data_dirs: Sequence[Path]) -> HookDecision | None:
    if _BYPASS.search(command):
        return HookDecision(False, "permission bypass is never needed or allowed (S5)")
    if _SECRET_READ.search(command) and "snoozehire" in command.lower():
        return HookDecision(False, "SnoozeHire secrets are typed by the engine, never read (SEC1)")
    if _SQLITE.search(command):
        return HookDecision(False, "use snoozehire commands, not the database directly (TM2)")
    lowered = command.lower()
    for root in data_dirs:
        text = str(root)
        if text and (text in command or text.lower() in lowered):
            return HookDecision(
                False,
                "SnoozeHire's data directory is managed by the engine; use snoozehire commands",
            )
    if "snoozehire_data_dir" in lowered and re.search(r"\b(cat|cp|rm|mv|tar|zip)\b", lowered):
        return HookDecision(False, "SnoozeHire's data directory is managed by the engine")
    return None


def evaluate_pre_tool_use(
    payload: Mapping[str, object],
    *,
    data_dirs: Sequence[Path],
    plugin_root: Path | None = None,
) -> HookDecision:
    """Decide one ``PreToolUse`` call (see the module docstring for the rules)."""
    tool = payload.get("tool_name")
    raw_input = payload.get("tool_input")
    if not isinstance(tool, str) or not isinstance(raw_input, dict):
        return HookDecision(True)
    tool_input = cast("dict[str, object]", raw_input)
    if tool == "Bash":
        command = tool_input.get("command")
        if isinstance(command, str):
            return _check_bash(command, data_dirs) or HookDecision(True)
        return HookDecision(True)
    if tool not in _FILE_TOOLS:
        return HookDecision(True)
    cwd_value = payload.get("cwd")
    cwd = Path(cwd_value) if isinstance(cwd_value, str) and cwd_value else None
    for path in _paths(tool_input, cwd):
        if _inside(path, data_dirs):
            return HookDecision(
                False, "SnoozeHire's data is read through snoozehire commands and engine tools"
            )
        if tool in _WRITE_TOOLS and plugin_root is not None and _inside(path, [plugin_root]):
            return HookDecision(
                False, "plugin and skill changes are proposed as reviewed diffs, never self-applied"
            )
    return HookDecision(True)


def run_pre_tool_use(
    stdin: TextIO, stdout: TextIO, stderr: TextIO, environ: Mapping[str, str] | None = None
) -> int:
    """Read the hook payload, print a denial if needed; always exit 0."""
    env = os.environ if environ is None else environ
    try:
        payload = json.loads(stdin.read() or "{}")
    except json.JSONDecodeError:
        print("snoozehire guard: unreadable hook input, allowing", file=stderr)
        return 0
    if not isinstance(payload, dict):
        return 0
    plugin_root = env.get("CLAUDE_PLUGIN_ROOT")
    decision = evaluate_pre_tool_use(
        cast("dict[str, object]", payload),
        data_dirs=protected_data_dirs(env),
        plugin_root=Path(plugin_root) if plugin_root else None,
    )
    output = decision.output()
    if output is not None:
        stdout.write(json.dumps(output) + "\n")
    return 0
