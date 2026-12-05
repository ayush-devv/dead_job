"""Submit-gate classification rules (ADR-0005 decision 4, R1).

``act`` refuses every control these rules call *submit-like*; only
``submit_application`` may press one. The rules, from ADR-0005:

1. ``type=submit`` / ``type=image`` controls of a form;
2. buttons whose accessible name matches submit, apply, send, finish or complete,
   when they sit inside a form (strong phrases such as "Submit application" count
   anywhere on the page);
3. on a step after a "Review your application" screen, every forward button of the form;
4. a site's own Submit control, named by its element id on that site
   (:data:`SITE_SUBMIT_IDS`: Naukri's "Apply").

A *control* here is anything that can act on a click: buttons, submit inputs,
``role=button`` elements (even with an ``href``), scripted elements (an ``onclick``
attribute or their own pointer cursor), and **links that do not just navigate**: a
same-document ``href`` (``#``, empty, ``javascript:``) or a link inside a form or dialog.
Controls that only hold a value (checkboxes, radios, text boxes, selects, and their
``role`` equivalents) are never controls in this sense, even when scripted.
An anchor styled as "Submit application" is therefore gated like a button, while an
ordinary "Apply now" link to another page is not. Containers (forms, dialogs, groups,
headings, alerts) are never click targets: a click on one lands on whatever control sits
at its centre.

A name that says submit or apply is submit-like even when it also mentions a code, an
email or a phone ("Verify email and submit application", "Confirm phone number and
apply"): only the code-and-verification phrases themselves ("Resend code", "Verify
code") are exempt from rule 2.

One documented relaxation (``allow_step_advance_submit``, see ``BrowserSettings``): a
``type=submit`` control whose *whole* name is a plain forward step ("Next", "Continue",
"Save and continue") is allowed outside a review step, because classic multi-page
forms post each step. Nothing else gets it: a ``type=submit`` "Back", "Edit", "Upload"
or "Resend code" posts the form too, so it stays submit-like. The BF2 backstop runs
after a step button, so even a lying "Next" can never produce a duplicate, and in a
dry run no step is ever sent (H4).

A second narrow exception (:func:`is_account_submit`, approved by the member): a
sign-in or create-account button a site labels "Submit" (Workday's overlay) is a step
when its panel holds only a user name and one or two passwords; never on a review step.

The rules work on :class:`ElementFacts`, gathered from the real element right before
the action, so a page cannot swap a ref to dodge the gate.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from enum import StrEnum
from urllib.parse import urlsplit

__all__ = [
    "CONTAINER_ROLES",
    "SITE_SUBMIT_IDS",
    "ElementFacts",
    "GateVerdict",
    "VerdictReason",
    "classify_control",
    "is_account_submit",
    "is_review_step",
    "is_site_submit",
    "is_step_control",
    "is_step_name",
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
_VERIFY_STEP = re.compile(
    r"^(verify|confirm) (the |my |your )?(code|otp|e-?mail|phone|phone number|number)$|^verify$"
)
"""The whole name of an OTP step's own button ("Verify code"): a closed list, matched in
full, so a name that also says submit or apply never qualifies."""
_ACCOUNT_STEP = re.compile(
    r"^(create (an |my |your )?account|register|sign up|sign in|log in|login)$"
)
"""The whole name of an account form's own button (seen live: SuccessFactors' "Create
Account"). It counts as a step only in a form with a password field, matched in full,
so "Create account and apply" or "Register and submit" never qualifies."""
_START_CHOICE = re.compile(r"^(apply manually|autofill with resume|use my last application)$")
"""The whole name of a choice that only opens the application form (seen live: Workday's
"Start Your Application" dialog; its "Apply Manually" was refused as a Submit, and the
form never opened). A closed list, matched in full and only outside a form: nothing is
filled yet, so nothing can be sent."""
_SIGN_IN_STEP = re.compile(r"^(sign in|log in|login|sign-in|log-in)$")
"""Signing in never sends an application, so this button is a step in any form (seen
live: a SuccessFactors "Sign In" in a form without a password field was refused, and
the run gave up on signing in)."""
_BACKWARD = re.compile(
    r"\b(back|previous|prev|edit|cancel|close|dismiss|discard|exit|remove|delete|change|"
    r"upload|attach|replace|save (as )?draft|add( another)?|show more|show less|learn more)\b"
)
_REVIEW_HEADING = re.compile(
    r"\breview (your |the )?(application|details|answers|and submit|& submit|before submit)"
    r"|\bpreview (your )?application\b|\bfinal review\b|^review$|\bconfirm (your )?details\b"
)
_BUTTON_ROLES = frozenset({"button", "link", "menuitem", "tab", "option"})
_VALUE_ROLES = frozenset({"checkbox", "radio", "switch", "textbox", "searchbox", "spinbutton"})
"""Roles of controls that only hold a value: a click toggles or focuses, never submits."""
CONTAINER_ROLES = frozenset(
    {"form", "dialog", "alertdialog", "group", "radiogroup", "heading", "alert"}
)
"""Roles that are never click targets for ``act`` (a click would land on a child)."""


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
    raw_href: str | None = None
    """The ``href`` attribute as written (None without one); ``href`` is resolved."""
    scripted: bool = False
    """A non-semantic element wired up as a control (``onclick`` or its own pointer)."""
    autocomplete: str = ""
    """The ``autocomplete`` attribute, lower-cased (``one-time-code`` marks an OTP box)."""
    inputmode: str = ""
    """The ``inputmode`` attribute, lower-cased (``numeric`` on most OTP boxes)."""
    haspopup: str = ""
    """The ``aria-haspopup`` attribute, lower-cased (``listbox`` on a custom dropdown)."""
    max_length: int = -1
    """An input's ``maxLength`` (-1 when unset)."""
    password_fields: int = 0
    """Password inputs in the element's form: one in a sign-in form, two (choose and
    retype) in a create-account form."""
    dom_id: str = ""
    """The element's ``id`` attribute (may repeat on a page, so never a selector)."""
    account_button_id: str = ""
    """``data-automation-id`` of the button this control is, or of the one button a
    Workday ``click_filter`` overlay covers (see :func:`is_account_submit`)."""
    account_button_text: str = ""
    """That button's own text."""
    scope_passwords: int = 0
    """Password inputs in the control's form, or else in its nearest ancestor that holds
    one (a Workday sign-in panel is not a ``<form>``)."""
    scope_identity_fields: int = 0
    """Plain text and email inputs in that same scope (the user name or email)."""
    scope_other_fields: int = -1
    """Any other field in that scope (selects, text areas, files, dates, radios...);
    -1 when unknown, which never qualifies."""

    @property
    def is_link(self) -> bool:
        """An anchor with an ``href`` or a ``role=link`` element."""
        return self.role == "link" or (
            self.tag == "a" and (self.href is not None or self.raw_href is not None)
        )

    @property
    def same_document_link(self) -> bool:
        """A link whose ``href`` does not load another page (``#``, empty, ``javascript:``)."""
        raw = self.raw_href if self.raw_href is not None else (self.href or "")
        raw = raw.strip().lower()
        return raw == "" or raw.startswith(("#", "javascript:"))

    @property
    def is_container(self) -> bool:
        """Forms, dialogs, groups, headings and alerts (never click targets)."""
        return self.role in CONTAINER_ROLES and self.tag not in {"button", "input", "a"}

    @property
    def is_button_like(self) -> bool:
        """Anything a click can make act: see the module docstring."""
        if self.tag == "button":
            return True
        if self.tag == "input":
            # A checkbox, radio or text box only holds a value, even with an onclick or a
            # pointer cursor (seen live: a SuccessFactors "I hereby confirm ..." checkbox
            # was refused as a Submit for the word "confirm"). The backstop still runs.
            return self.type in {"submit", "button", "image", "reset"}
        if self.tag in {"select", "textarea"} or self.role in _VALUE_ROLES:
            return False
        if self.role == "button":
            return True  # an explicit role=button, even on an anchor with an href
        if self.is_link:
            return self.same_document_link or self.in_form or self.in_dialog
        return self.role in _BUTTON_ROLES or (self.scripted and not self.is_container)


class VerdictReason(StrEnum):
    """Why the gate decided what it did (logged, PR-6)."""

    NOT_A_CONTROL = "not_a_control"
    TYPE_SUBMIT = "type_submit"
    SUBMIT_NAME = "submit_name"
    REVIEW_STEP = "review_step"
    LABEL_FOR_SUBMIT = "label_for_submit"
    STEP_ADVANCE = "step_advance"
    SITE_SUBMIT = "site_submit"
    START_CHOICE = "start_choice"
    ACCOUNT_STEP = "account_step"
    ORDINARY = "ordinary"


@dataclass(frozen=True, slots=True)
class GateVerdict:
    """The gate's decision for one control."""

    submit_like: bool
    reason: VerdictReason


def is_review_step(headings: list[str]) -> bool:
    """True when the page is a "Review your application" step (ADR-0005 rule 3)."""
    return any(_REVIEW_HEADING.search(normalise_name(h)) for h in headings)


def is_step_name(name: str) -> bool:
    """True when the whole name is a plain forward step: "Next", "Continue", "Save and
    continue", or the verification step's own "Verify code" (the only names the
    step-advance relaxation accepts). "Back", "Edit", "Upload", "Resend code" or
    "Verify email and submit application" are not step names."""
    norm = normalise_name(name)
    return bool(_ADVANCE.fullmatch(norm) or _VERIFY_STEP.fullmatch(norm))


def is_step_control(facts: ElementFacts) -> bool:
    """True for a plain forward step (:func:`is_step_name`), for a "Sign in" / "Log in"
    button in any form, and for an account form's own button ("Create account",
    "Register", "Sign up") in a form with a password field: making an account or signing
    in is a step of the application, not its Submit."""
    if is_step_name(facts.name):
        return True
    name = normalise_name(facts.name)
    if _SIGN_IN_STEP.fullmatch(name):
        return True
    return facts.password_fields > 0 and bool(_ACCOUNT_STEP.fullmatch(name))


_ACCOUNT_BUTTON_IDS = frozenset({"signInSubmitButton", "createAccountSubmitButton"})
"""Workday's own sign-in and create-account buttons (``data-automation-id``)."""
_ACCOUNT_CONTROL_NAMES = re.compile(
    r"^(submit|sign in|log in|login|create (an |my |your )?account)$"
)


def is_account_submit(facts: ElementFacts) -> bool:
    """True for a sign-in or create-account form's own button that a site labels
    "Submit" (seen live: Workday's click_filter overlay over "Sign In" is named "Submit",
    and every sign-in on those tenants was refused). The member approved this narrow
    exception on 2026-12-05. ALL must hold:

    * the control's whole name is "Submit" or the account action itself;
    * the button it is (or the overlay covers) is Workday's sign-in/create-account button
      by automation id, or its own text is exactly the account action;
    * its form (or nearest panel holding a password) has one or two password inputs,
      at most one plain text/email input, and no other field at all.

    An application form has fields besides a user name and a password, so its Submit
    never qualifies; the review step and the step-advance setting are checked by the
    caller, and the BF2 backstop still runs after the press."""
    if not _ACCOUNT_CONTROL_NAMES.fullmatch(normalise_name(facts.name)):
        return False
    own_text = normalise_name(facts.account_button_text)
    if not (
        facts.account_button_id in _ACCOUNT_BUTTON_IDS
        or _SIGN_IN_STEP.fullmatch(own_text)
        or _ACCOUNT_STEP.fullmatch(own_text)
    ):
        return False
    return (
        1 <= facts.scope_passwords <= 2
        and facts.scope_identity_fields <= 1
        and facts.scope_other_fields == 0
    )


SITE_SUBMIT_IDS: dict[str, frozenset[str]] = {"naukri.com": frozenset({"apply-button"})}
"""Per site, the element ids of a Submit that no name or form rule can see: Naukri's
"Apply" sends the application at once and sits outside any form, under a word ("Apply")
the gate cannot treat as a submit everywhere. Keyed to the id, never to the name, so
"Apply on company site" (``company-site-button``) stays an ordinary control."""


def is_site_submit(facts: ElementFacts) -> bool:
    """True for a site's own Submit control (:data:`SITE_SUBMIT_IDS`) on that site."""
    if not facts.dom_id:
        return False
    host = (urlsplit(facts.frame_url).hostname or "").lower()
    return any(
        (host == site or host.endswith("." + site)) and facts.dom_id in ids
        for site, ids in SITE_SUBMIT_IDS.items()
    )


def _names_submit(name: str, *, in_form: bool) -> bool:
    """Rule 2. A strong submit phrase wins over everything; the code and verification
    phrases are exempt only as themselves: a submit or apply verb elsewhere in the name
    still counts ("Confirm phone number and apply")."""
    if not name:
        return False
    if _STRONG_SUBMIT.search(name):
        return True
    rest = _NOT_SUBMIT.sub(" ", name)
    return in_form and bool(_WEAK_SUBMIT.search(rest))


def classify_control(
    facts: ElementFacts, *, review_step: bool, allow_step_advance_submit: bool = True
) -> GateVerdict:
    """Classify one control for the submit gate (ADR-0005 decision 4)."""
    if facts.label_for_submit:
        return GateVerdict(True, VerdictReason.LABEL_FOR_SUBMIT)
    if is_site_submit(facts):
        return GateVerdict(True, VerdictReason.SITE_SUBMIT)
    if not facts.is_button_like:
        return GateVerdict(False, VerdictReason.NOT_A_CONTROL)
    name = normalise_name(facts.name)
    in_form = facts.in_form or facts.in_dialog
    if not facts.in_form and _START_CHOICE.fullmatch(name):
        return GateVerdict(False, VerdictReason.START_CHOICE)
    if allow_step_advance_submit and not review_step and is_account_submit(facts):
        return GateVerdict(False, VerdictReason.ACCOUNT_STEP)
    if _names_submit(name, in_form=in_form):
        return GateVerdict(True, VerdictReason.SUBMIT_NAME)
    form_submit = facts.in_form and (
        (facts.tag == "button" and facts.type in {"", "submit"})
        or (facts.tag == "input" and facts.type in {"submit", "image"})
    )
    if review_step and in_form and not _BACKWARD.search(name):
        return GateVerdict(True, VerdictReason.REVIEW_STEP)
    if form_submit:
        if allow_step_advance_submit and is_step_control(facts) and not review_step:
            return GateVerdict(False, VerdictReason.STEP_ADVANCE)
        return GateVerdict(True, VerdictReason.TYPE_SUBMIT)
    return GateVerdict(False, VerdictReason.ORDINARY)
