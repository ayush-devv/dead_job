"""Submit-gate classification rules (ADR-0005 decision 4, R1).

``act`` refuses every control these rules call *submit-like*; only
``submit_application`` may press one. The rules, from ADR-0005:

1. ``type=submit`` / ``type=image`` controls of a form;
2. buttons whose accessible name matches submit, apply, send, finish or complete,
   when they sit inside a form (strong phrases such as "Submit application" count
   anywhere on the page);
3. on a step after a "Review your application" screen, every forward button of the form.

One documented relaxation (``allow_step_advance_submit``, see ``BrowserSettings``): a
``type=submit`` control whose name is plainly a step button ("Next", "Continue",
"Save and continue") is allowed outside a review step, because classic multi-page
forms post each step. The BF2 backstop runs after it, so even a lying "Next" can never
produce a duplicate.

The rules work on :class:`ElementFacts`, gathered from the real element right before
the action, so a page cannot swap a ref to dodge the gate.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from enum import StrEnum

__all__ = [
    "ElementFacts",
    "GateVerdict",
    "VerdictReason",
    "classify_control",
    "is_review_step",
    "normalise_name",
]

_SPACE = re.compile(r"\s+")
_DECORATIONS = " >*:.!" + "".join(map(chr, (0x2192, 0xBB, 0x203A)))
"""Arrows, chevrons and asterisks stripped from control names."""

_STRONG_SUBMIT = re.compile(
    r"\b(submit|send|finish|complete|confirm)\b.{0,20}\b(application|applying)\b|\bsubmit\b"
)
_WEAK_SUBMIT = re.compile(r"\b(apply|send|finish|complete|done|confirm)\b")
_NOT_SUBMIT = re.compile(
    r"\b(re-?send|send)\b.{0,25}\b(code|otp|link|e-?mail|verification|again)\b"
    r"|\b(send|get) (me )?(a |the )?(new )?(code|otp)\b"
    r"|\b(verify|confirm)\b.{0,15}\b(code|otp|e-?mail|phone|number)\b"
    r"|\bapply (filter|filters|coupon)\b"
)
_ADVANCE = re.compile(
    r"^(next|continue|proceed|next step|go to next step|continue to next step|"
    r"save (and|&) continue|save (and|&) next|continue to step \d+|next page)$"
)
_BACKWARD = re.compile(
    r"\b(back|previous|prev|edit|cancel|close|dismiss|discard|exit|remove|delete|change|"
    r"upload|attach|replace|save (as )?draft|add( another)?|show more|show less|learn more)\b"
)
_REVIEW_HEADING = re.compile(
    r"\breview (your |the )?(application|details|answers|and submit|& submit|before submit)"
    r"|\bpreview (your )?application\b|\bfinal review\b|^review$|\bconfirm (your )?details\b"
)
_BUTTON_ROLES = frozenset({"button", "link", "menuitem", "tab", "option"})


def normalise_name(name: str) -> str:
    """Lower-case and collapse whitespace; strip decorations like arrows and asterisks."""
    text = _SPACE.sub(" ", name).strip().lower()
    return text.strip(_DECORATIONS)


@dataclass(frozen=True, slots=True)
class ElementFacts:
    """What the gate knows about one element, read from the live DOM."""

    tag: str
    type: str = ""
    role: str = ""
    name: str = ""
    in_form: bool = False
    in_dialog: bool = False
    href: str | None = None
    editable: bool = False
    multiline: bool = False
    password: bool = False
    file_input: bool = False
    label_for_submit: bool = False
    visible: bool = True
    disabled: bool = False
    frame_url: str = ""
    stable_selector: str = ""
    form_action: str = ""
    """Where the field's form posts (resolved URL); typing into a form that posts off
    the pinned hosts is refused like typing on an off-domain page (S3)."""

    @property
    def is_button_like(self) -> bool:
        """Buttons, submit inputs and button-role elements."""
        if self.tag == "button":
            return True
        if self.tag == "input" and self.type in {"submit", "button", "image", "reset"}:
            return True
        return self.role in _BUTTON_ROLES and not self.href


class VerdictReason(StrEnum):
    """Why the gate decided what it did (logged, PR-6)."""

    NOT_A_CONTROL = "not_a_control"
    TYPE_SUBMIT = "type_submit"
    SUBMIT_NAME = "submit_name"
    REVIEW_STEP = "review_step"
    LABEL_FOR_SUBMIT = "label_for_submit"
    STEP_ADVANCE = "step_advance"
    ORDINARY = "ordinary"


@dataclass(frozen=True, slots=True)
class GateVerdict:
    """The gate's decision for one control."""

    submit_like: bool
    reason: VerdictReason


def is_review_step(headings: list[str]) -> bool:
    """True when the page is a "Review your application" step (ADR-0005 rule 3)."""
    return any(_REVIEW_HEADING.search(normalise_name(h)) for h in headings)


def _names_submit(name: str, *, in_form: bool) -> bool:
    if not name or _NOT_SUBMIT.search(name):
        return False
    if _STRONG_SUBMIT.search(name):
        return True
    return in_form and bool(_WEAK_SUBMIT.search(name))


def classify_control(
    facts: ElementFacts, *, review_step: bool, allow_step_advance_submit: bool = True
) -> GateVerdict:
    """Classify one control for the submit gate (ADR-0005 decision 4)."""
    if facts.label_for_submit:
        return GateVerdict(True, VerdictReason.LABEL_FOR_SUBMIT)
    if not facts.is_button_like:
        return GateVerdict(False, VerdictReason.NOT_A_CONTROL)
    name = normalise_name(facts.name)
    in_form = facts.in_form or facts.in_dialog
    if _names_submit(name, in_form=in_form):
        return GateVerdict(True, VerdictReason.SUBMIT_NAME)
    form_submit = facts.in_form and (
        (facts.tag == "button" and facts.type in {"", "submit"})
        or (facts.tag == "input" and facts.type in {"submit", "image"})
    )
    if review_step and in_form and not _BACKWARD.search(name):
        return GateVerdict(True, VerdictReason.REVIEW_STEP)
    if form_submit:
        step_button = (
            bool(_ADVANCE.fullmatch(name))
            or bool(_BACKWARD.search(name))
            or bool(_NOT_SUBMIT.search(name))
        )
        if allow_step_advance_submit and step_button and not review_step:
            return GateVerdict(False, VerdictReason.STEP_ADVANCE)
        return GateVerdict(True, VerdictReason.TYPE_SUBMIT)
    return GateVerdict(False, VerdictReason.ORDINARY)
