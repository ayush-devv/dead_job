"""Resume reading by "script + AI" on the real engine (ON1, ON2, T7, H7).

The setup wizard (:class:`snoozehire.app.console.EngineResumeImporter`) and
``snoozehire profile import --ai`` read a resume in two passes:

1. the deterministic importer (:func:`read_resume`), which keeps the numbered source
   lines the second pass cites;
2. :func:`read_with_ai`: the tool-less extraction step
   (:class:`~snoozehire.profile.ai_import.LlmResumeExtractor`, STANDARD tier) on the
   member's own driver, wrapped in a :class:`~snoozehire.driver.metered.MeteredDriver`.
   Its usage is recorded through the policy layer against a T7 budget of its own
   (``resume-import-<id>``, BUILD_BRIEF rule 3), and the kill switch is checked before
   the step (H7). Only facts traceable to the member's own lines are proposed.

:func:`read_with_ai` never raises and never saves. When the pass cannot run (no Claude
token yet, the kill switch, a budget stop, a broken output) the returned
:class:`~snoozehire.profile.ai_import.AiProposal` says why, and the script's facts
stand. The member confirms the proposal before anything is added to the fact bank.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Sequence
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING, Final

from snoozehire.contracts._base import MemberId
from snoozehire.contracts.config import ModelBudgetConfig
from snoozehire.contracts.errors import BudgetExceeded, ConfigError, KillSwitchEngaged
from snoozehire.contracts.resume import ImportFormat
from snoozehire.driver.claude_code import TOKEN_INVALID
from snoozehire.driver.metered import MeteredDriver
from snoozehire.profile.ai_import import AiProposal, LlmResumeExtractor
from snoozehire.profile.importer import ImportResult, ResumeImporter
from snoozehire.profile.readers import SourceLine, read_lines

if TYPE_CHECKING:
    from .engine import Engine

__all__ = [
    "IMPORT_BUDGET_PREFIX",
    "import_budget_id",
    "read_resume",
    "read_with_ai",
]

_log = logging.getLogger(__name__)

IMPORT_BUDGET_PREFIX: Final = "resume-import-"
"""Prefix of the T7 budget subject one AI reading of a resume is charged to."""

CLAUDE_SETUP_NOTE: Final = (
    "The AI reading needs your Claude Code token (setup step 'Claude Code token'); "
    "only the script read your resume."
)
KILL_SWITCH_NOTE: Final = "The kill switch is engaged, so the AI did not read your resume."
BUDGET_NOTE: Final = "The AI reading stopped at its model budget; only the script's facts stand."


def import_budget_id() -> str:
    """A fresh budget subject for one AI reading (a valid opportunity-style identifier)."""
    return f"{IMPORT_BUDGET_PREFIX}{uuid.uuid4().hex[:12]}"


def read_resume(
    path: Path, *, member_id: MemberId, fmt: ImportFormat | None = None, version: int = 1
) -> tuple[ImportResult, list[SourceLine]]:
    """The script's reading of ``path`` and the numbered lines the AI pass sees.

    Raises ``ValueError`` (or a reader error) when the file cannot be read."""
    found, lines = read_lines(path, fmt)
    result = ResumeImporter().parse(
        lines, member_id=member_id, file_name=path.name, fmt=found, version=version
    )
    return result, lines


def _budgets(engine: Engine, member_id: MemberId) -> ModelBudgetConfig:
    """The member's T7 budgets; the defaults before the wizard saved a config."""
    try:
        return engine.configs.get(member_id).budgets
    except ConfigError:
        return ModelBudgetConfig()


def _failure_note(metered: MeteredDriver, exc: Exception) -> str:
    last = metered.steps[-1] if metered.steps else None
    if last is not None and (last.error or "").startswith(TOKEN_INVALID):
        return CLAUDE_SETUP_NOTE
    if isinstance(exc, BudgetExceeded) or metered.exhausted:
        return BUDGET_NOTE
    return f"The AI reading did not finish ({type(exc).__name__}); only the script's facts stand."


async def read_with_ai(
    engine: Engine,
    member_id: MemberId,
    result: ImportResult,
    lines: Sequence[SourceLine],
) -> AiProposal:
    """Let the AI propose what the script missed in ``lines`` (ON1); never raises.

    ``result`` is left unchanged: the proposal holds the traceable facts and the refused
    ones (with reasons) for the member to confirm."""
    budgets = _budgets(engine, member_id)

    async def guard() -> None:
        if await engine.policy.kill_switch.is_engaged(member_id):
            msg = "resume reading stopped"
            raise KillSwitchEngaged(msg)

    metered = MeteredDriver(
        engine.driver,
        engine.policy,
        member_id=member_id,
        opportunity_id=import_budget_id(),
        budgets=budgets,
        known_portal=True,
        guard=guard,
    )
    work = replace(result)  # extend() swaps the copy's fact bank, never the caller's
    try:
        merged = await LlmResumeExtractor(budgets=budgets).extend(work, lines, metered)
    except KillSwitchEngaged:
        return AiProposal(note=KILL_SWITCH_NOTE)
    except Exception as exc:
        # Only the error type is logged: a model error can quote the resume (SEC1).
        _log.warning("AI resume reading for %s failed: %s", member_id, type(exc).__name__)
        return AiProposal(note=_failure_note(metered, exc), usage=metered.used)
    return merged.proposal()
