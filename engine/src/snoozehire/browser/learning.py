"""Learning loop (X6, B2, S3, ADR-0005 decision 6).

After a tier-2 success, the masked action trace becomes a **proposed** tier-1 adapter: a
unified diff that adds a small scripted adapter module. After a tier-2 run that parked,
the steps it got through become a **proposed playbook** (a skill diff) that says how
far the generic flow got and why it stopped. Proposals are written to the member's
proposals directory for review (or a PR); nothing is ever applied automatically, and
the repository is never touched (S3).

The trace holds stable selectors and field labels only, never typed values: the
generated adapter looks every answer up again through the member's answer provider.
"""

from __future__ import annotations

import difflib
import json
import re
import uuid
from collections.abc import Callable, Sequence
from datetime import datetime
from pathlib import Path
from typing import Protocol, runtime_checkable

from snoozehire.contracts.adapters import AdapterProposal, ProposalStatus

from .evidence import TraceEntry, safe_segment

__all__ = [
    "ProposalWriter",
    "TracedSession",
    "proposal_steps",
    "proposed_playbook_name",
    "render_adapter_module",
    "render_playbook",
]

_PROPOSED_DIR = "engine/src/snoozehire/adapters/proposed"
_PLAYBOOK_DIR = "skills"
_UNSAFE_MD = re.compile(r"[`\r\n|<>]+")


@runtime_checkable
class TracedSession(Protocol):
    """A session that keeps the masked step trace the learning loop reads (BF3, X6);
    :class:`~snoozehire.browser.session.GatedSession` is one."""

    @property
    def trace(self) -> Sequence[TraceEntry]:
        """Masked steps so far: selectors and labels, never typed values."""
        ...


_STEP_ACTIONS = {
    "goto": "goto",
    "type": "fill",
    "select": "select",
    "check": "check",
    "uncheck": "uncheck",
    "click": "click",
    "upload": "upload",
    "submit_application": "submit",
}


def proposal_steps(trace: Sequence[TraceEntry]) -> list[dict[str, str]]:
    """Turn a masked trace into replayable steps (selector + label, no values)."""
    steps: list[dict[str, str]] = []
    for entry in trace:
        kind = _STEP_ACTIONS.get(entry.action)
        if kind is None or entry.outcome not in {"ok", ""}:
            continue
        if kind == "goto":
            steps.append({"kind": "goto", "url": entry.target})
            continue
        if not entry.selector:
            continue
        step = {"kind": kind, "selector": entry.selector, "label": entry.label}
        if kind == "upload":
            step["artifact"] = entry.value_hint or "resume"
        steps.append(step)
    while steps and steps[0]["kind"] == "goto" and len(steps) > 1 and steps[1]["kind"] == "goto":
        steps.pop(0)
    return steps


def proposed_playbook_name(portal_host: str) -> str:
    """The skill name of a proposed playbook for ``portal_host``, e.g.
    ``playbook-proposed-careers-acme-test`` (at most 64 characters, a valid skill name)."""
    slug = safe_segment(portal_host.replace(".", "-"), limit=46).lower()
    return f"playbook-proposed-{slug}"


def _class_name(adapter: str) -> str:
    return (
        "".join(part.capitalize() for part in re.split(r"[^A-Za-z0-9]+", adapter) if part)
        + "Adapter"
    )


def render_adapter_module(adapter: str, host: str, steps: Sequence[dict[str, str]]) -> str:
    """Render the Python source of a proposed scripted tier-1 adapter."""
    steps_src = ",\n".join(
        "        ScriptStep(" + ", ".join(f"{k}={v!r}" for k, v in step.items()) + ")"
        for step in steps
    )
    return (
        f'"""Proposed tier-1 adapter for {host} (X6). Generated from a tier-2 trace;\n'
        f'review it and add fixtures before merging (X4). Nothing applied it automatically."""\n\n'
        "from __future__ import annotations\n\n"
        "from snoozehire.adapters.base import ScriptedAdapter, ScriptStep\n"
        "from snoozehire.contracts.jobs import PortalKind\n\n\n"
        f"class {_class_name(adapter)}(ScriptedAdapter):\n"
        f'    """Scripted flow observed on {host}."""\n\n'
        f"    adapter_name = {adapter!r}\n"
        "    portal_kind = PortalKind.UNKNOWN\n"
        f"    hosts = ({host!r},)\n"
        "    steps = (\n"
        f"{steps_src},\n"
        "    )\n"
    )


def _md(text: str) -> str:
    """Page-derived text made inert for a Markdown list item (untrusted, S3)."""
    return _UNSAFE_MD.sub(" ", text).strip()[:120]


def render_playbook(name: str, host: str, steps: Sequence[dict[str, str]], reason: str) -> str:
    """Render the ``SKILL.md`` of a proposed portal playbook from a parked tier-2 run."""
    lines = [
        "---",
        f"name: {name}",
        f"description: Proposed playbook for {host}, observed on a tier-2 run that parked. "
        "Review before use (X6).",
        "---",
        "",
        f"# {host} (proposed)",
        "",
        "Generated from a tier-2 trace; nothing applied it automatically (X6, S3).",
        f"The run parked: {_md(reason) or 'no reason given'}.",
        "",
        "## Observed steps",
    ]
    for index, step in enumerate(steps, start=1):
        if step["kind"] == "goto":
            lines.append(f"{index}. Open `{_md(step.get('url', ''))}`.")
        else:
            label = _md(step.get("label", ""))
            where = f"`{_md(step['selector'])}`" + (f" ({label})" if label else "")
            lines.append(f"{index}. {step['kind'].capitalize()} {where}.")
    lines += [
        "",
        "## Next",
        "- Resolve why the run parked, then extend these steps up to the review page.",
        "- Press the final Submit only with `submit_application`.",
        "",
    ]
    return "\n".join(lines)


class ProposalWriter:
    """Writes adapter proposals as reviewable diffs into ``out_dir`` (never the repo)."""

    def __init__(self, out_dir: Path, *, clock: Callable[[], datetime]) -> None:
        self._out_dir = out_dir
        self._clock = clock

    @property
    def out_dir(self) -> Path:
        """Where proposals are written (the member's proposals directory)."""
        return self._out_dir

    def propose(
        self, *, member_id: str, portal_host: str, trace: Sequence[TraceEntry]
    ) -> AdapterProposal | None:
        """Write a proposal from a successful tier-2 ``trace``; None when nothing to learn."""
        steps = proposal_steps(trace)
        if not any(s["kind"] == "submit" for s in steps):
            return None
        adapter = "proposed_" + safe_segment(portal_host.replace(".", "_"), limit=48).lower()
        source = render_adapter_module(adapter, portal_host, steps)
        return self._write(
            member_id, adapter, portal_host, f"{_PROPOSED_DIR}/{adapter}.py", source, steps
        )

    def propose_playbook(
        self, *, member_id: str, portal_host: str, trace: Sequence[TraceEntry], reason: str
    ) -> AdapterProposal | None:
        """Write a playbook proposal from a tier-2 run that parked; None without steps."""
        steps = [s for s in proposal_steps(trace) if s["kind"] != "submit"]
        if not any(s["kind"] != "goto" for s in steps):
            return None
        name = proposed_playbook_name(portal_host)
        source = render_playbook(name, portal_host, steps, reason)
        return self._write(
            member_id, name, portal_host, f"{_PLAYBOOK_DIR}/{name}/SKILL.md", source, steps
        )

    def _write(
        self,
        member_id: str,
        adapter: str,
        portal_host: str,
        path: str,
        source: str,
        steps: Sequence[dict[str, str]],
    ) -> AdapterProposal:
        diff = "".join(
            difflib.unified_diff(
                [], source.splitlines(keepends=True), fromfile="/dev/null", tofile=f"b/{path}"
            )
        )
        proposal = AdapterProposal(
            id=f"proposal-{uuid.uuid4().hex[:12]}",
            member_id=member_id,
            adapter=adapter,
            portal_host=portal_host,
            diff=diff,
            trace=[f"{s['kind']} {s.get('selector') or s.get('url', '')}" for s in steps],
            status=ProposalStatus.PROPOSED,
            created_at=self._clock(),
        )
        self._out_dir.mkdir(parents=True, exist_ok=True)
        (self._out_dir / f"{proposal.id}.diff").write_text(diff, encoding="utf-8")
        (self._out_dir / f"{proposal.id}.json").write_text(
            json.dumps(proposal.model_dump(mode="json"), indent=2), encoding="utf-8"
        )
        return proposal
