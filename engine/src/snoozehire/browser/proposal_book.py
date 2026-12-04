"""Review of the X6 proposals the learning loop wrote (:mod:`.learning`).

The member sees every proposal in the console and decides (X6: nothing is applied
silently):

* **playbook proposals** (a ``SKILL.md`` written after a parked tier-2 run): *accept*
  installs the playbook into the member's own playbooks folder
  (:func:`~snoozehire.config.paths.playbooks_dir`), and later tier-2 runs on that site
  load it next to the portal playbook. The shared skills folder (the repository, the
  package or the server image) is never written (S3, TM2).
* **adapter proposals** (a Python module after a tier-2 submit): *accept* only marks it
  accepted, so a developer can take the diff into the code base with fixtures (X4).
  Code is never patched by the engine (S3).

*Reject* marks a proposal rejected (and removes the playbook it installed, if any).
"""

from __future__ import annotations

import json
import re
import shutil
from pathlib import Path

from pydantic import ValidationError

from snoozehire.config.paths import member_dir, playbooks_dir
from snoozehire.contracts.adapters import AdapterProposal, ProposalStatus
from snoozehire.profile.store import atomic_write
from snoozehire.server.skills import SKILL_NAME

from .learning import proposed_playbook_name

__all__ = ["PLAYBOOK_PREFIX", "ProposalBook", "is_playbook", "proposal_source"]

PLAYBOOK_PREFIX = "playbook-"
_PROPOSAL_ID = re.compile(r"^proposal-[0-9a-f]{12}$")
_MAX_LISTED = 500


def is_playbook(proposal: AdapterProposal) -> bool:
    """True for a playbook proposal (a skill), False for an adapter (code)."""
    return proposal.adapter.startswith(PLAYBOOK_PREFIX)


def proposal_source(proposal: AdapterProposal) -> str:
    """The proposed file's full text, rebuilt from the diff's added lines (every
    proposal adds one new file). The path named inside the diff is never used."""
    lines: list[str] = []
    for line in proposal.diff.splitlines():
        if line.startswith("+++"):
            continue
        if line.startswith("+"):
            lines.append(line[1:])
    return "\n".join(lines) + ("\n" if lines else "")


def _installed_text(proposal: AdapterProposal) -> str:
    """The playbook as installed: the member reviewed and accepted it, so its
    description says so (a run picks skills by their description)."""
    return proposal_source(proposal).replace(
        f"description: Proposed playbook for {proposal.portal_host},",
        f"description: Accepted playbook for {proposal.portal_host} (reviewed by the member),",
        1,
    )


def _holds(target: Path, text: str) -> bool:
    try:
        return (target / "SKILL.md").read_text(encoding="utf-8") == text
    except OSError:
        return False


class ProposalBook:
    """The member's proposals under ``<member>/proposals`` and the playbooks they
    accepted under ``<member>/playbooks`` (see the module docstring)."""

    def __init__(self, data_dir: Path) -> None:
        self._data_dir = data_dir

    def _proposals(self, member_id: str) -> Path:
        return member_dir(self._data_dir, member_id) / "proposals"

    def for_member(self, member_id: str) -> list[AdapterProposal]:
        """The member's proposals, newest first; unreadable files are left out."""
        folder = self._proposals(member_id)
        if not folder.is_dir():
            return []
        found: list[AdapterProposal] = []
        for path in sorted(folder.glob("proposal-*.json"))[-_MAX_LISTED * 2 :]:
            proposal = self._load(path)
            if proposal is not None and proposal.member_id == member_id:
                found.append(proposal)
        found.sort(key=lambda p: p.created_at, reverse=True)
        return found[:_MAX_LISTED]

    def get(self, member_id: str, proposal_id: str) -> AdapterProposal | None:
        """One of the member's proposals; None for an unknown or malformed ID."""
        if not _PROPOSAL_ID.fullmatch(proposal_id):
            return None
        proposal = self._load(self._proposals(member_id) / f"{proposal_id}.json")
        if proposal is None or proposal.member_id != member_id:
            return None
        return proposal

    def decide(self, member_id: str, proposal_id: str, *, accept: bool) -> AdapterProposal:
        """Accept or reject one proposal (see the module docstring). Raises ValueError
        for an unknown proposal or a playbook name that is not a valid skill name."""
        proposal = self.get(member_id, proposal_id)
        if proposal is None:
            msg = "no such proposal"
            raise ValueError(msg)
        if is_playbook(proposal):
            name = proposal.adapter
            if not SKILL_NAME.fullmatch(name):
                msg = "the proposed playbook name is not a valid skill name"
                raise ValueError(msg)
            target = playbooks_dir(self._data_dir, member_id) / name
            installed = _installed_text(proposal)
            if accept:
                atomic_write(target / "SKILL.md", installed)
            elif proposal.status is ProposalStatus.ACCEPTED and _holds(target, installed):
                # Only this proposal's own text: another accepted proposal for the same
                # host may have replaced it since.
                shutil.rmtree(target)
        status = ProposalStatus.ACCEPTED if accept else ProposalStatus.REJECTED
        decided = proposal.model_copy(update={"status": status})
        atomic_write(
            self._proposals(member_id) / f"{proposal.id}.json",
            json.dumps(decided.model_dump(mode="json"), indent=2),
        )
        return decided

    def installed_playbook(self, member_id: str, portal_host: str) -> str | None:
        """The accepted playbook a tier-2 run on ``portal_host`` loads, or None."""
        name = proposed_playbook_name(portal_host.lower())
        if not SKILL_NAME.fullmatch(name):
            return None
        if (playbooks_dir(self._data_dir, member_id) / name / "SKILL.md").is_file():
            return name
        return None

    @staticmethod
    def _load(path: Path) -> AdapterProposal | None:
        try:
            return AdapterProposal.model_validate_json(path.read_text(encoding="utf-8"))
        except (OSError, ValidationError):
            return None
