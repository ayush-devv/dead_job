"""Shared machinery of the tier-1 adapters (X2, A5, A6, BF2, BF7, BF11, ON8, R2, X6).

* :func:`fill_fields` answers parsed form fields from the member's answer provider and
  acts on them through the gated session. Unknown or low-confidence required answers
  are collected for parking, never guessed (BF11); sensitive fields are hard stops
  (BF7, S4).
* :class:`BaseFormAdapter` implements ``detect -> fill -> submit -> verify`` for a
  portal described by host patterns, a form scope and submit selectors. Multi-step
  portals override :meth:`BaseFormAdapter.fill`.
* :class:`ScriptedAdapter` replays recorded steps; the X6 learning loop proposes
  subclasses of it.

Adapters never touch the raw browser: only :class:`~snoozehire.contracts.adapters.ApplySession`.
"""

from __future__ import annotations

import asyncio
import re
from collections.abc import Sequence
from dataclasses import dataclass, field, replace
from typing import ClassVar, Protocol, runtime_checkable

from bs4 import BeautifulSoup, Tag

from snoozehire.browser.confirm import detect_confirmation
from snoozehire.browser.hosts import host_matches, host_of
from snoozehire.browser.services import ObservedSession
from snoozehire.browser.session import fit_to_length
from snoozehire.browser.values import is_consent_label
from snoozehire.contracts.adapters import (
    CONTRACT_VERSION,
    ApplyContext,
    ApplyOutcome,
    ApplyStatus,
    FillReport,
)
from snoozehire.contracts.errors import FailureKind, GateRefusalCode
from snoozehire.contracts.jobs import ParkInfo, ParkReason, PortalKind
from snoozehire.contracts.policy import PolicyRefusal
from snoozehire.contracts.resume import Answer, AnswerValue, OutputFormat, ScreeningQuestion
from snoozehire.contracts.tools import (
    ActAction,
    ActInput,
    ActOutput,
    EvidenceKind,
    SubmitApplicationInput,
    SubmitApplicationOutput,
    SubmitStatus,
    UploadArtifact,
)

from .fields import id_upload_reason, sensitive_reason
from .forms import (
    Choice,
    FieldKind,
    FormField,
    attr,
    css_for,
    find_button,
    is_hidden,
    owned_list,
    parse_fields,
    soup_of,
    text_of,
)

__all__ = [
    "MODEL_REPORT_LABEL",
    "NEEDS_ANSWER_PREFIX",
    "QUESTION_SEPARATOR",
    "AppliesOffsite",
    "BaseFormAdapter",
    "ExplainsMisses",
    "FillProgress",
    "ScriptStep",
    "ScriptedAdapter",
    "SubmittedDuringFill",
    "act",
    "answer_text",
    "fill_fields",
    "match_choice",
    "needs_answer_question",
    "note_miss",
    "outcome_from_submit",
    "report_from",
]

_SUBMIT_TEXT = re.compile(
    r"^(submit|submit application|send application|apply|finish|complete)\b", re.I
)
_NEXT_TEXT = re.compile(
    r"^(next|continue|save (and|&) continue|continue to next step|review|review your application|proceed)$",
    re.I,
)
NEEDS_ANSWER_PREFIX = "no saved answer for: "
"""How a ``needs_answer`` park names its question (``ParkInfo.detail``, BF11, ON8)."""

_NUMBER_WITH_UNIT = re.compile(r"\s*(\d+(?:\.\d+)?)\s*[A-Za-z][A-Za-z .]*")
"""A typed answer such as "0 days" or "12.75 LPA": a number and its unit."""
_NUMBER_REJECTED = re.compile(
    r"\binvalid input\b|\benter an? (?:whole |decimal |valid )?number\b|"
    r"\bmust be a (?:whole |decimal )?number\b|\bonly (?:numbers|digits)\b|\bdigits only\b",
    re.I,
)
"""Field errors a site shows when it wanted a bare number."""
_DECIMAL = re.compile(r"\s*\d+\.\d+\s*")
_WITH_COUNTRY_CODE = re.compile(r"\s*\+\d{1,3}[\s-]+(\d[\d\s-]{5,}\d)\s*")
"""A phone number typed with its country code ("+1 555 0100 199")."""


def bare_number(value: str) -> str | None:
    """``value`` as the number a number-only field takes: the unit dropped ("0 days" ->
    "0"), a bare decimal as its whole part ("1.4" -> "1": completed units, never
    rounded up), a phone number without its country code; None when ``value`` is not a
    number at all."""
    unit = _NUMBER_WITH_UNIT.fullmatch(value)
    if unit is not None:
        return unit.group(1)
    if _DECIMAL.fullmatch(value):
        return str(int(float(value)))
    phone = _WITH_COUNTRY_CODE.fullmatch(value)
    if phone is not None:
        return re.sub(r"\D", "", phone.group(1))
    return None


def _number_error_near(tag: Tag) -> bool:
    """True when the smallest container holding ``tag`` (and no other field) shows a
    "number expected" error."""
    node = tag.parent
    for _ in range(4):
        if not isinstance(node, Tag):
            return False
        if len(node.select("input, select, textarea")) > 1:
            return False
        if _NUMBER_REJECTED.search(text_of(node)):
            return True
        node = node.parent
    return False


MODEL_REPORT_LABEL = "Unverified report from the apply run (page text, not checked): "
"""Prefix of every park detail a model wrote (``park_job``), so the member never reads
it as the engine's own finding in the console or a notification (S3)."""

QUESTION_SEPARATOR = " | question: "
"""Joins a tier-2 park's detail and the question it asks (``park_job`` with a question,
BF11); :func:`needs_answer_question` reads the question back after it."""

_YES = frozenset({"yes", "y", "true"})
_NO = frozenset({"no", "n", "false"})


class SubmittedDuringFill(Exception):
    """The BF2 backstop saw a confirmation during ``fill`` (an unplanned submit)."""

    def __init__(self, output: ActOutput) -> None:
        super().__init__("the form was submitted by a non-Submit control")
        self.output = output


class AppliesOffsite(Exception):
    """The job applies on the company's own site, at ``url`` (LinkedIn's "Apply on
    company website", B1): the engine runs the job again there; nothing was filled."""

    def __init__(self, url: str) -> None:
        super().__init__("the job applies on the company's website")
        self.url = url


@dataclass(slots=True)
class FillProgress:
    """What filling achieved so far."""

    filled: int = 0
    unanswered: list[ScreeningQuestion] = field(default_factory=list[ScreeningQuestion])
    park: ParkInfo | None = None
    skipped: list[str] = field(default_factory=list[str])
    typed: dict[str, FormField] = field(default_factory=dict[str, FormField])
    """The text fields typed, by selector (to find any the page emptied again)."""
    unfit: dict[str, str] = field(default_factory=dict[str, str])
    """Question text -> the member's saved answer, for an unanswered question whose saved
    answer matches none of the form's options (so the park says so)."""


@runtime_checkable
class ExplainsMisses(Protocol):
    """An answer provider that can say why it gave no answer (see :func:`note_miss`)."""

    async def unmatched(
        self, question: ScreeningQuestion, *, country: str | None = None
    ) -> str | None:
        """The member's saved answer to ``question`` when it fits none of its options."""
        ...


async def note_miss(ctx: ApplyContext, question: ScreeningQuestion, progress: FillProgress) -> None:
    """Add ``question`` to the unanswered ones, noting a saved answer that fits none of
    its options: the park then says that instead of "no saved answer" (seen live: a saved
    "Telecom, Fintech" against technology options read as a missing answer)."""
    progress.unanswered.append(question)
    if isinstance(ctx.answers, ExplainsMisses):
        try:
            saved = await ctx.answers.unmatched(question, country=ctx.job.country)
        except Exception:  # an explanation only; never fails the fill
            saved = None
        if saved:
            progress.unfit[question.text] = saved


_TYPED_KINDS = frozenset({FieldKind.TEXT, FieldKind.TEXTAREA, FieldKind.NUMBER})


def report_from(progress: FillProgress, *, ready: bool) -> FillReport:
    """Turn progress into the contract's :class:`FillReport` (ready only when clean)."""
    park = progress.park
    if park is None and progress.unanswered:
        first = progress.unanswered[0]
        saved = progress.unfit.get(first.text)
        detail = f"{NEEDS_ANSWER_PREFIX}{first.text[:200]}"
        if saved:
            options = ", ".join(o[:60] for o in first.options[:12])
            detail = (
                f"saved answer {saved[:120]!r} matches none of the options [{options[:400]}]"
                f"{QUESTION_SEPARATOR}{first.text[:200]}"
            )
        park = ParkInfo(
            reason=ParkReason.NEEDS_ANSWER,
            detail=detail,
            action="answer the question once; it is saved for next time (ON8)",
            step="fill",
        )
    clean = ready and park is None and not progress.unanswered
    return FillReport(
        fields_filled=progress.filled,
        unanswered=list(progress.unanswered),
        ready_to_submit=clean,
        park=park,
    )


def needs_answer_question(detail: str) -> str | None:
    """The question a ``needs_answer`` park asks, from its ``ParkInfo.detail``: the
    tier-1 form (:data:`NEEDS_ANSWER_PREFIX` plus the question), a tier-2 park's
    question (after :data:`QUESTION_SEPARATOR`), or else a tier-2 run's own one-line
    detail without the :data:`MODEL_REPORT_LABEL` (and any note before it), so the
    member's answer is saved under the question itself (ON8). None when the detail
    names no question."""
    text = detail.strip()
    _, separated, asked = text.rpartition(QUESTION_SEPARATOR)
    if separated:
        text = asked
    elif MODEL_REPORT_LABEL in text:
        text = text.split(MODEL_REPORT_LABEL, 1)[1]
    text = text.strip()
    if text.lower().startswith(NEEDS_ANSWER_PREFIX):
        text = text[len(NEEDS_ANSWER_PREFIX) :].strip()
    text = " ".join(text.split())
    return text[:500] or None


async def act(ctx: ApplyContext, request: ActInput) -> ActOutput:
    """``session.act`` that turns a BF2 backstop hit into :class:`SubmittedDuringFill`."""
    output = await ctx.session.act(request)
    if output.submitted_unplanned:
        raise SubmittedDuringFill(output)
    return output


def answer_text(value: AnswerValue) -> str:
    """Render an answer value as form text."""
    if isinstance(value, bool):
        return "Yes" if value else "No"
    if isinstance(value, int | float):
        return str(int(value)) if float(value).is_integer() else f"{value:g}"
    if isinstance(value, list):
        return ", ".join(value)
    return value


def _norm(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", text.lower()).strip()


def _whole(text: str) -> re.Pattern[str]:
    """``text`` as a pattern that never matches inside a longer number: a "1" is not the
    start of "12+ years" (seen live: a years answer of "1" typed into a list picked
    "12+ years" by its prefix)."""
    head = r"(?<!\d)" if text[:1].isdigit() else ""
    tail = r"(?!\d)" if text[-1:].isdigit() else ""
    return re.compile(head + re.escape(text) + tail)


def match_choice(options: Sequence[Choice], value: AnswerValue) -> Choice | None:
    """Pick the option matching ``value``: exact label/value, yes/no, prefix, contains;
    a number never matches inside a longer one (:func:`_whole`)."""
    wanted = _norm(answer_text(value))
    if not wanted:
        return None
    usable = [c for c in options if c.value != "" or _norm(c.label) not in {"", "select", "choose"}]
    for choice in usable:
        if wanted in {_norm(choice.label), _norm(choice.value)}:
            return choice
    if wanted in _YES | _NO:
        group = _YES if wanted in _YES else _NO
        for choice in usable:
            first = _norm(choice.label).split(" ", 1)[0] if choice.label else ""
            if first in group or _norm(choice.value) in group:
                return choice
    for choice in usable:
        label = _norm(choice.label)
        if label and (_whole(wanted).match(label) or _whole(label).match(wanted)):
            return choice
    for choice in usable:
        label = _norm(choice.label)
        if label and (_whole(wanted).search(label) or _whole(label).search(wanted)):
            return choice
    return None


async def _answer(ctx: ApplyContext, form_field: FormField) -> Answer | None:
    return await ctx.answers.answer(form_field.question(), country=ctx.job.country)


def _hard_stop(form_field: FormField) -> ParkReason | None:
    reason = sensitive_reason(form_field.label)
    if reason is None and form_field.kind is FieldKind.FILE:
        reason = id_upload_reason(form_field.label)
    return reason


_COVER_INPUT = re.compile(r"cover", re.IGNORECASE)
_RESUME_INPUT = re.compile(r"resume|(?<![a-z])cv(?![a-z])", re.IGNORECASE)


async def _upload(ctx: ApplyContext, form_field: FormField, progress: FillProgress) -> None:
    key = form_field.key
    # Seen live (Greenhouse): the file input's label is its button ("Attach"), so the
    # resume was never attached; the input's own id ("resume", "cover_letter") says it.
    ident = f"{form_field.selector} {form_field.name or ''}"
    if key == "cover_letter" or (key != "resume" and _COVER_INPUT.search(ident)):
        if ctx.job.cover_letter is None:
            if form_field.required:
                progress.unanswered.append(form_field.question())
            return
        artifact = UploadArtifact.COVER_LETTER
    elif key == "resume" or "upload" in form_field.label.lower() or _RESUME_INPUT.search(ident):
        artifact = UploadArtifact.RESUME
    else:
        if form_field.required:
            progress.unanswered.append(form_field.question())
        return
    output = await act(
        ctx, ActInput(target=form_field.selector, action=ActAction.UPLOAD, artifact=artifact)
    )
    if output.ok:
        progress.filled += 1
    elif form_field.required:
        progress.park = ParkInfo(
            reason=ParkReason.UPLOAD_BLOCKED,
            detail=output.detail[:300],
            step="fill",
            action="upload the resume by hand",
        )


async def _apply(ctx: ApplyContext, form_field: FormField, answer: Answer) -> ActOutput | None:
    target = form_field.selector
    if form_field.kind in {FieldKind.SELECT, FieldKind.RADIO}:
        choice = match_choice(form_field.options, answer.value)
        if choice is None:
            return None
        if form_field.kind is FieldKind.SELECT:
            return await act(
                ctx, ActInput(target=target, action=ActAction.SELECT, value=choice.label)
            )
        return await act(ctx, ActInput(target=choice.selector or target, action=ActAction.CHECK))
    if form_field.kind is FieldKind.CHECKBOXES:
        values = answer.value if isinstance(answer.value, list) else [answer.value]
        picks = [match_choice(form_field.options, v) for v in values]
        if not picks or any(p is None for p in picks):
            return None
        output: ActOutput | None = None
        for choice in dict.fromkeys(p for p in picks if p is not None):
            output = await act(ctx, ActInput(target=choice.selector, action=ActAction.CHECK))
            if not output.ok:
                return output
        return output
    if form_field.kind is FieldKind.CHECKBOX:
        wanted = (
            answer.value
            if isinstance(answer.value, bool)
            else _norm(answer_text(answer.value)) in _YES
        )
        action = ActAction.CHECK if wanted else ActAction.UNCHECK
        return await act(ctx, ActInput(target=target, action=action))
    text = answer_text(answer.value)
    text = fit_to_length(text, form_field.max_length)
    if form_field.kind is not FieldKind.TEXTAREA:
        text = " ".join(text.split())
    output = await act(ctx, ActInput(target=target, action=ActAction.TYPE, value=text))
    if output.ok and form_field.suggestions:
        await _pick_suggestion(ctx, form_field, text)
    return output


_SUGGESTION_POLLS = 6
_SUGGESTION_WAIT_S = 0.5
_STEP_POLL_S = 0.5
_LIST_CONFIDENCE = 0.7
"""How sure an answer must be to pick from a type-ahead's opened list."""


async def _repick(ctx: ApplyContext, form_field: FormField) -> bool:
    """Type a pre-filled type-ahead's own text again (which opens its list) and pick the
    matching suggestion; False when the list offers no match."""
    text = " ".join(form_field.value.split())
    typed = await act(ctx, ActInput(target=form_field.selector, action=ActAction.TYPE, value=text))
    return typed.ok and await _pick_suggestion(ctx, form_field, text)


async def _answer_from_list(
    ctx: ApplyContext, form_field: FormField, options: Sequence[Tag]
) -> Tag | None:
    """The suggestion the member's answer picks when the field is asked again with its
    opened list as the options (so "1" year can fit "1-2 years"); None when the answer
    fits none of them or is unsure."""
    labels = [text_of(o) for o in options]
    asked = replace(form_field, options=tuple(Choice(label=t, value=t) for t in labels))
    answer = await _answer(ctx, asked)
    if answer is None or answer.confidence < _LIST_CONFIDENCE:
        return None
    choice = match_choice(asked.options, answer.value)
    return None if choice is None else options[labels.index(choice.label)]


async def _pick_suggestion(ctx: ApplyContext, form_field: FormField, typed: str) -> bool:
    """Click the suggestion of a type-ahead field that starts with (else contains) what
    was typed. Seen live (LinkedIn): the location field kept the city typed but unpicked,
    the step never advanced and the job was set aside as stuck; its list gets its id
    only once open, so the list is found through the field on every look. False when no
    suggestion matched (the field stays as typed)."""
    wanted = _norm(typed)
    opened = False
    for poll in range(_SUGGESTION_POLLS):
        if poll == _SUGGESTION_POLLS // 2 and ctx.job.portal is not PortalKind.LINKEDIN:
            # Seen live (Greenhouse's react-select): typing leaves the list shut and the
            # answer never picked, so required questions stayed empty; a click on the
            # field opens its list (filtered by what was typed). Never on LinkedIn,
            # where every action is charged to the day's budget.
            opened = (
                await act(ctx, ActInput(target=form_field.selector, action=ActAction.CLICK))
            ).ok
        soup = soup_of(await ctx.session.html())
        box = owned_list(soup, form_field.selector, form_field.suggestions)
        options = (
            [o for o in box.select("[role=option]") if not is_hidden(o)]
            if isinstance(box, Tag)
            else []
        )
        if options:
            texts = [(_norm(text_of(o)), o) for o in options]
            whole = _whole(wanted)
            chosen = next((o for t, o in texts if whole.match(t)), None) or next(
                (o for t, o in texts if wanted and whole.search(t)), None
            )
            if chosen is None and wanted[:1].isdigit():  # a number: "1" may fit "1-2 years"
                chosen = await _answer_from_list(ctx, form_field, options)
            if chosen is None or not css_for(chosen):
                return False
            output = await act(ctx, ActInput(target=css_for(chosen), action=ActAction.CLICK))
            if not output.ok or not opened:
                return output.ok
            return _shows(soup_of(await ctx.session.html()), form_field.selector, text_of(chosen))
        await asyncio.sleep(_SUGGESTION_WAIT_S)
    return False


def _shows(soup: BeautifulSoup, selector: str, picked: str) -> bool:
    """True when the field at ``selector`` shows ``picked`` as its value: its own, or the
    chosen value its control draws next to it (react-select's ``single-value``)."""
    node = soup.select_one(selector.removeprefix("css="))
    wanted = _norm(picked)
    for _ in range(4):
        if not isinstance(node, Tag):
            return False
        if wanted and wanted in _norm(f"{attr(node, 'value')} {text_of(node)}"):
            return True
        node = node.parent
    return False


_OPT_IN = re.compile(
    r"\b(follow|save this|marketing|newsletters?|promotion\w*|offers|updates|subscribe|"
    r"job alerts?|contact(?:ed)? (?:me|about)|future (?:job )?opportunit\w*|sms|whatsapp|"
    r"text messages?)\b",
    re.I,
)
"""Boxes that opt the member into something besides the application (following the
company, saving the answers, marketing, alerts, being contacted about other openings)."""
_BINDING = re.compile(
    r"\b(certif\w*|declar\w*|attest\w*|true|accurate|correct|waive\w*|"
    r"arbitration|background|drug|credit check|criminal|bond|non[- ]?compete|relocat\w*)\b",
    re.I,
)
"""Boxes that bind the member to more than a notice (declaring the application true,
waivers, arbitration, checks, bonds, non-competes, relocation): asked unless the member
answered them (a truth declaration is ticked only once the member opted in)."""


def _required_consent(form_field: FormField) -> bool:
    """A box the form requires that only consents or acknowledges ("I consent", "I accept
    the Terms & Conditions and Privacy Policy", "I am 16 or older and have read the Privacy
    Notice"): ticked when the member has no answer of their own for it. Seen live
    (LinkedIn): a required "I consent" under the employer's privacy statement was never
    ticked and the job was set aside as stuck. Terms and privacy boxes are plain consent
    by the member's standing decision (2026-12-04): each new wording of one parked the job
    to ask it again. Never an optional box, an opt-in (:data:`_OPT_IN`) or a binding one
    (:data:`_BINDING`), whatever its consent wording."""
    return (
        form_field.kind is FieldKind.CHECKBOX
        and form_field.required
        and is_consent_label(form_field.label)
        and not _OPT_IN.search(form_field.label)
        and not _BINDING.search(form_field.label)
    )


async def fill_fields(
    ctx: ApplyContext,
    fields: Sequence[FormField],
    progress: FillProgress,
    *,
    min_confidence: float = 0.7,
    skip_keys: frozenset[str] = frozenset(),
) -> None:
    """Answer and fill ``fields``; collect unanswered required questions (BF11)."""
    for form_field in fields:
        if progress.park is not None:
            return
        if form_field.kind is FieldKind.PASSWORD or form_field.key in skip_keys:
            continue
        stop = _hard_stop(form_field)
        if stop is not None:
            if form_field.required:
                progress.park = ParkInfo(
                    reason=stop,
                    detail=f"sensitive field: {form_field.label[:200]}",
                    action="fill this field yourself or approve it",
                    step="fill",
                )
                return
            progress.skipped.append(form_field.label)
            continue
        if form_field.kind is FieldKind.FILE:
            await _upload(ctx, form_field, progress)
            continue
        answer = await _answer(ctx, form_field)
        if answer is None and form_field.suggestions and form_field.value.strip():
            # Seen live (LinkedIn): the site pre-filled the city from the member's profile
            # into its location type-ahead but never picked it from the list, so the
            # step would not advance. The site's own text is typed again and picked.
            if await _repick(ctx, form_field):
                progress.filled += 1
            continue
        if answer is None and _required_consent(form_field):
            ticked = await act(ctx, ActInput(target=form_field.selector, action=ActAction.CHECK))
            if ticked.ok:
                progress.filled += 1
                continue
        if answer is None:
            if form_field.required:
                await note_miss(ctx, form_field.question(), progress)
            else:
                progress.skipped.append(form_field.label)
            continue
        if answer.confidence < min_confidence:
            if form_field.required:
                progress.park = ParkInfo(
                    reason=ParkReason.LOW_CONFIDENCE,
                    detail=f"not sure how to answer: {form_field.label[:200]}",
                    action="answer the question",
                    step="fill",
                )
                return
            progress.skipped.append(form_field.label)
            continue
        output = await _apply(ctx, form_field, answer)
        if output is None or not output.ok:
            if output is not None and output.refused is GateRefusalCode.OFF_DOMAIN_TYPING:
                progress.park = ParkInfo(
                    reason=ParkReason.OTHER, detail="form is off the pinned domains"
                )
                return
            if form_field.required:
                progress.unanswered.append(form_field.question())
            continue
        progress.filled += 1
        if form_field.kind in _TYPED_KINDS:
            progress.typed[form_field.selector] = form_field


def wiped_fields(html: str, progress: FillProgress, scope: str | None) -> list[FormField]:
    """Text fields typed in this fill that the page shows empty again. Seen live
    (Greenhouse): the first field, typed as the page loaded, was emptied when its script
    took over, and the form was refused at Submit ("First Name is required"). Only a page
    that shows typed values in its markup (as React's does) can tell: when no typed field
    shows its value, the markup says nothing and none is reported."""
    if not progress.typed:
        return []
    now = {f.selector: f for f in parse_fields(html, scope=scope)}
    shown = [now[s] for s in progress.typed if s in now]
    if not any(f.value.strip() for f in shown):
        return []
    return [progress.typed[f.selector] for f in shown if not f.value.strip()]


_POLICY_RETRY = {
    PolicyRefusal.KILL_SWITCH.value,
    PolicyRefusal.PAUSED.value,
    PolicyRefusal.OUTSIDE_RUN_WINDOW.value,
}
_DUPLICATE = {PolicyRefusal.DUPLICATE.value, GateRefusalCode.ALREADY_SUBMITTED.value}
_CONFIRMED = frozenset({ApplyStatus.SUBMITTED, ApplyStatus.SUBMITTED_UNPLANNED})


def outcome_from_submit(out: SubmitApplicationOutput) -> ApplyOutcome:
    """Map ``submit_application``'s output to an :class:`ApplyOutcome` (X2, BF2, H4)."""
    evidence = list(out.evidence)
    if out.status is SubmitStatus.SUBMITTED:
        return ApplyOutcome(
            status=ApplyStatus.SUBMITTED,
            confirmation_url=out.confirmation_url,
            confirmation_text=out.detail or "confirmed",
            evidence=evidence,
        )
    if out.status is SubmitStatus.UNKNOWN:
        return ApplyOutcome(status=ApplyStatus.UNKNOWN, reason=out.detail, evidence=evidence)
    if out.status is SubmitStatus.DRY_RUN:
        return ApplyOutcome(status=ApplyStatus.READY, reason=out.detail, evidence=evidence)
    refusal = out.refusal or ""
    if refusal in _DUPLICATE:
        return ApplyOutcome(
            status=ApplyStatus.FAILED,
            failure=FailureKind.PERMANENT,
            reason=f"already submitted ({refusal})",
            evidence=evidence,
        )
    if refusal in _POLICY_RETRY:
        return ApplyOutcome(
            status=ApplyStatus.FAILED,
            failure=FailureKind.RETRIABLE,
            reason=refusal,
            evidence=evidence,
        )
    reasons = {
        PolicyRefusal.CAP_REACHED.value: (ParkReason.BUDGET_EXCEEDED, "wait for tomorrow's cap"),
        PolicyRefusal.AUTONOMY_OFF.value: (ParkReason.OTHER, "auto-submit is off: submit by hand"),
        GateRefusalCode.UNKNOWN_TARGET.value: (
            ParkReason.SELECTOR_BROKEN,
            "check the form by hand",
        ),
        GateRefusalCode.ATS_LOOP_INCOMPLETE.value: (ParkReason.OTHER, "finish tailoring first"),
        GateRefusalCode.EVIDENCE_MISSING.value: (ParkReason.OTHER, "evidence capture failed"),
    }
    reason, action = reasons.get(refusal, (ParkReason.OTHER, "check the application by hand"))
    return ApplyOutcome(
        status=ApplyStatus.PARKED,
        reason=f"submit refused: {refusal}",
        park=ParkInfo(
            reason=reason, detail=f"{refusal}: {out.detail}"[:500], action=action, step="submit"
        ),
        evidence=evidence,
    )


class BaseFormAdapter:
    """A single-page tier-1 adapter; subclasses set the class attributes (X2, X5)."""

    adapter_name: ClassVar[str] = "base"
    portal_kind: ClassVar[PortalKind] = PortalKind.UNKNOWN
    host_patterns: ClassVar[tuple[str, ...]] = ()
    url_patterns: ClassVar[tuple[str, ...]] = ()
    html_markers: ClassVar[tuple[str, ...]] = ()
    form_scope: ClassVar[str | None] = None
    submit_selectors: ClassVar[tuple[str, ...]] = ()
    min_confidence: ClassVar[float] = 0.7
    accepted_resume_formats: ClassVar[tuple[OutputFormat, ...]] = (
        OutputFormat.PDF,
        OutputFormat.DOCX,
    )
    """What the portal's resume upload takes, most preferred first (C11). A portal that
    rejects PDF sets ``(OutputFormat.DOCX,)`` and gets a DOCX resume."""

    @property
    def name(self) -> str:
        """Unique adapter name (X5)."""
        return self.adapter_name

    @property
    def resume_formats(self) -> tuple[OutputFormat, ...]:
        """The resume formats the portal accepts (C11; read by the spine)."""
        return self.accepted_resume_formats

    @property
    def portal(self) -> PortalKind:
        """The portal this adapter handles."""
        return self.portal_kind

    @property
    def contract_version(self) -> str:
        """The adapter contract version implemented (X5)."""
        return CONTRACT_VERSION

    def detect(self, url: str, html: str | None = None) -> float:
        """Confidence that this adapter handles ``url`` (B1)."""
        host = host_of(url)
        if any(re.search(p, host) for p in self.host_patterns):
            return 0.95
        if any(re.search(p, url, re.I) for p in self.url_patterns):
            return 0.9
        if html and any(marker in html for marker in self.html_markers):
            return 0.6
        return 0.0

    async def page_html(self, ctx: ApplyContext) -> str:
        """The current page HTML (untrusted)."""
        return await ctx.session.html()

    async def fields(self, ctx: ApplyContext, html: str) -> list[FormField]:
        """The fields to fill on the current page."""
        del ctx
        return parse_fields(html, scope=self.form_scope)

    async def prepare(self, ctx: ApplyContext) -> ParkInfo | None:
        """Navigate to the form if needed; return a park to stop."""
        del ctx
        return None

    async def fill(self, ctx: ApplyContext) -> FillReport:
        """Fill the single-page form (A5)."""
        park = await self.prepare(ctx)
        progress = FillProgress(park=park)
        if park is None:
            html = await self.page_html(ctx)
            await fill_fields(
                ctx, await self.fields(ctx, html), progress, min_confidence=self.min_confidence
            )
        if progress.park is None:
            wiped = wiped_fields(await self.page_html(ctx), progress, self.form_scope)
            if wiped:
                # Typed once more; a field still empty after that is caught at Submit.
                again = FillProgress()
                await fill_fields(ctx, wiped, again, min_confidence=self.min_confidence)
                progress.park = again.park
        ready = progress.park is None and await self.submit_target(ctx) is not None
        report = report_from(progress, ready=ready)
        if report.ready_to_submit:
            report.evidence = [await ctx.session.save_evidence(EvidenceKind.SCREENSHOT, "filled")]
        return report

    async def submit_target(self, ctx: ApplyContext) -> str | None:
        """The selector of the Submit control on the current page."""
        html = await ctx.session.html()
        soup = soup_of(html)
        for selector in self.submit_selectors:
            css = selector.removeprefix("css=")
            if any(not is_hidden(t) for t in soup.select(css)):
                return f"css={css}"
        return find_button(html, _SUBMIT_TEXT, scope=self.form_scope)

    async def submit(self, ctx: ApplyContext) -> ApplyOutcome:
        """Press Submit through ``submit_application`` only (ADR-0005, R1)."""
        target = await self.submit_target(ctx)
        if target is None:
            return ApplyOutcome(
                status=ApplyStatus.PARKED,
                reason="no Submit control found",
                park=ParkInfo(
                    reason=ParkReason.SELECTOR_BROKEN, detail="no Submit control", step="submit"
                ),
            )
        return outcome_from_submit(
            await ctx.session.submit_application(SubmitApplicationInput(target=target))
        )

    async def verify(self, ctx: ApplyContext) -> ApplyOutcome:
        """Confirm the submitted state from the page (A6, BF2); never resubmits.

        Confirmation text alone proves nothing: a "Thanks for applying!" footer can sit
        on the form page itself. So this reports ``submitted`` only when the gated
        session saw a *new* confirmation after its own press (``submit_status``, when
        the session observes it) and the page no longer shows a Submit control; anything
        else is ``unknown`` and goes to a re-check, never counted as sent (BF2, R1)."""
        session = ctx.session
        if isinstance(session, ObservedSession) and session.submit_status not in _CONFIRMED:
            return ApplyOutcome(
                status=ApplyStatus.UNKNOWN,
                reason="the gate saw no new confirmation after Submit",
            )
        url = await session.current_url()
        html = await session.html()
        conf = detect_confirmation(url, text_of(soup_of(html).body), portal=self.portal)
        if conf is None:
            return ApplyOutcome(status=ApplyStatus.UNKNOWN, reason="no confirmation on the page")
        if self.submit_on_screen(html):
            return ApplyOutcome(
                status=ApplyStatus.UNKNOWN,
                reason="the form's Submit control is still on the page",
            )
        return ApplyOutcome(
            status=ApplyStatus.SUBMITTED, confirmation_url=conf.url, confirmation_text=conf.text
        )

    def submit_on_screen(self, html: str) -> bool:
        """True when ``html`` still shows a visible Submit control of this portal's form
        (read from the page, whatever :meth:`submit_target` is overridden to do)."""
        soup = soup_of(html)
        for selector in self.submit_selectors:
            if any(not is_hidden(t) for t in soup.select(selector.removeprefix("css="))):
                return True
        return find_button(html, _SUBMIT_TEXT, scope=self.form_scope) is not None


_ERROR_MARKED = "[role=alert], .artdeco-inline-feedback--error"
"""Elements a page marks as an error message."""
_FIELD_ERROR = re.compile(
    r"\b(?:this field is required|(?:is|are) required|required field|enter (?:a )?valid|"
    r"(?:numbers|digits) only|invalid (?:input|value|entry|format|number)|"
    r"please (?:enter|select|choose|make|provide) (?:a |an |your )?"
    r"(?:valid|selection|answer|response|option|value)|"
    r"(?:enter|must be) a (?:whole |decimal )?number|must be (?:between|at least|at most))\b",
    re.I,
)
"""Validation messages read from plain text, where a page marks them no other way."""


def _field_label_near(node: Tag, labels: dict[str, str]) -> str:
    """The label of the one field in the smallest container around ``node`` holding a
    field; '' when that container holds several fields or none is known."""
    parent = node.parent
    for _ in range(5):
        if not isinstance(parent, Tag):
            return ""
        controls = parent.select("input, select, textarea")
        if controls:
            found = {labels[css_for(c)] for c in controls if css_for(c) in labels}
            return found.pop() if len(found) == 1 else ""
        parent = parent.parent
    return ""


class MultiStepAdapter(BaseFormAdapter):
    """A form spread over several pages or modal steps with Next/Continue buttons."""

    max_steps: ClassVar[int] = 12
    next_pattern: ClassVar[re.Pattern[str]] = _NEXT_TEXT
    next_selectors: ClassVar[tuple[str, ...]] = ()
    load_wait_s: ClassVar[float] = 5.0
    """How long a step may take to show its Next or Submit control (a loading window)."""

    async def _loaded_step(self, ctx: ApplyContext) -> str:
        """The step's HTML once it shows a Next or Submit control, waiting at most
        :attr:`load_wait_s`; else as it is. Seen live (LinkedIn): the Easy Apply window was
        still loading (a spinner, no controls) and the job was parked as broken."""
        html = await self.page_html(ctx)
        waited = 0.0
        while waited < self.load_wait_s:
            if await self.submit_target(ctx) is not None:
                return html
            if await self.next_target(ctx, html) is not None:
                return html
            await asyncio.sleep(_STEP_POLL_S)
            waited += _STEP_POLL_S
            html = await self.page_html(ctx)
        return html

    async def before_step(self, ctx: ApplyContext, html: str) -> ParkInfo | None:
        """Hook run on each step before its fields are filled."""
        del ctx, html
        return None

    async def fill_extras(self, ctx: ApplyContext, progress: FillProgress) -> None:
        """Hook run on each step after the native fields (custom widgets)."""
        del ctx, progress

    async def _bare_numbers(self, ctx: ApplyContext) -> bool:
        """After a step would not advance: each text field whose own error says it wanted
        a number is retyped as one. "0 days" becomes "0"; a decimal such as "1.4" years
        becomes the whole number "1" (completed units, never rounded up). Seen live
        (LinkedIn): "0 days" and "1.4" were "Invalid input" and the jobs were set aside
        as stuck. Only fields showing such an error are touched. True when one was."""
        html = await self.page_html(ctx)
        soup = soup_of(html)
        flagged = {css_for(tag) for tag in soup.select("input") if _number_error_near(tag)}
        if not flagged:
            return False
        retyped = False
        for typed in await self.fields(ctx, html):
            if typed.kind is not FieldKind.TEXT or typed.selector not in flagged:
                continue
            bare = bare_number(typed.value)
            if bare is None or bare == typed.value.strip():
                continue
            output = await act(
                ctx, ActInput(target=typed.selector, action=ActAction.TYPE, value=bare)
            )
            retyped = retyped or output.ok
        return retyped

    async def _step_errors(self, ctx: ApplyContext) -> list[str]:
        """The validation messages the step shows, each after its field's label when one
        field holds it ("I consent: This field is required"); labels and messages only,
        never values. Seen live (LinkedIn): the page's "This field is required" sits in
        a plain paragraph the session's own probe does not see, and the park said only
        "the step did not advance: "."""
        html = await self.page_html(ctx)
        soup = soup_of(html)
        root = soup.select_one(self.form_scope) if self.form_scope else soup
        if root is None:
            return []
        labels: dict[str, str] = {}
        for parsed in await self.fields(ctx, html):
            for selector in (parsed.selector, *(c.selector for c in parsed.options)):
                labels.setdefault(selector, parsed.label)
        marked = {id(t) for t in root.select(_ERROR_MARKED)}
        errors: list[str] = []
        for node in root.find_all(True):
            text = text_of(node)
            if not text or len(text) > 200 or node.name in {"label", "legend", "option"}:
                continue
            if id(node) not in marked and (
                node.find(True) is not None or not _FIELD_ERROR.search(text)
            ):
                continue
            if is_hidden(node):
                continue
            label = _field_label_near(node, labels)
            if not label and id(node) not in marked:
                continue  # plain text names no one field ("Fields marked * are required")
            errors.append(f"{label[:80]}: {text}" if label else text)
        return list(dict.fromkeys(errors))[:4]

    async def next_target(self, ctx: ApplyContext, html: str) -> str | None:
        """The selector of the step's forward button."""
        del ctx
        soup = soup_of(html)
        for selector in self.next_selectors:
            css = selector.removeprefix("css=")
            if any(not is_hidden(t) for t in soup.select(css)):
                return f"css={css}"
        return find_button(html, self.next_pattern, scope=self.form_scope)

    async def fill(self, ctx: ApplyContext) -> FillReport:
        """Fill every step until the Submit step (A5); park on anything unclear."""
        park = await self.prepare(ctx)
        progress = FillProgress(park=park)
        for _ in range(self.max_steps):
            if progress.park is not None:
                return report_from(progress, ready=False)
            html = await self._loaded_step(ctx)
            progress.park = await self.before_step(ctx, html)
            if progress.park is not None:
                break
            html = await self.page_html(ctx)
            await fill_fields(
                ctx, await self.fields(ctx, html), progress, min_confidence=self.min_confidence
            )
            if progress.park is None:
                await self.fill_extras(ctx, progress)
            if progress.park is not None or progress.unanswered:
                break
            if await self.submit_target(ctx) is not None:
                report = report_from(progress, ready=True)
                report.evidence = [
                    await ctx.session.save_evidence(EvidenceKind.SCREENSHOT, "filled")
                ]
                return report
            target = await self.next_target(ctx, await self.page_html(ctx))
            if target is None:
                progress.park = ParkInfo(
                    reason=ParkReason.SELECTOR_BROKEN,
                    detail="no Next or Submit control",
                    step="fill",
                )
                break
            output = await act(ctx, ActInput(target=target, action=ActAction.CLICK))
            if output.refused is GateRefusalCode.SUBMIT_LIKE_CONTROL:
                report = report_from(progress, ready=True)
                return report
            if output.refused is GateRefusalCode.GATE_CLOSED and ctx.job.dry_run:
                # H4/H6: a dry run never sends a step; it ends here, filled and ready.
                report = report_from(progress, ready=True)
                report.evidence = [
                    await ctx.session.save_evidence(EvidenceKind.SCREENSHOT, "filled")
                ]
                return report
            if (not output.ok or not output.page_changed) and await self._bare_numbers(ctx):
                # Once per step: the site rejected a number typed with its unit.
                output = await act(ctx, ActInput(target=target, action=ActAction.CLICK))
            if not output.ok or not output.page_changed:
                why = [*output.blockers, *await self._step_errors(ctx), output.detail[:200]]
                reasons = "; ".join(dict.fromkeys(w for w in why if w))
                progress.park = ParkInfo(
                    reason=ParkReason.STUCK,
                    detail=f"the step did not advance: {reasons}"[:500],
                    action="check the form for errors",
                    step="fill",
                )
                break
        else:
            progress.park = ParkInfo(reason=ParkReason.STUCK, detail="too many steps", step="fill")
        return report_from(progress, ready=False)


@dataclass(frozen=True, slots=True)
class ScriptStep:
    """One replayable step of a scripted adapter (X6)."""

    kind: str
    selector: str = ""
    label: str = ""
    url: str = ""
    artifact: str = "resume"


_STEP_FIELD_KINDS: dict[str, FieldKind] = {
    "upload": FieldKind.FILE,
    "select": FieldKind.SELECT,
    "check": FieldKind.CHECKBOX,
    "uncheck": FieldKind.CHECKBOX,
}
"""The form-field kind of a recorded step (anything else is typed text)."""


class ScriptedAdapter(BaseFormAdapter):
    """Replays recorded steps; answers are looked up again by label (X6)."""

    hosts: ClassVar[tuple[str, ...]] = ()
    steps: ClassVar[tuple[ScriptStep, ...]] = ()

    def detect(self, url: str, html: str | None = None) -> float:
        """High confidence on the recorded hosts only."""
        del html
        return 0.9 if any(host_matches(host_of(url), h) for h in self.hosts) else 0.0

    @staticmethod
    def step_field(step: ScriptStep) -> FormField:
        """``step`` as a required form field, so a recorded step gets the same checks
        as a parsed one in :func:`fill_fields` (BF7, S4, BF11)."""
        return FormField(
            kind=_STEP_FIELD_KINDS.get(step.kind, FieldKind.TEXT),
            label=step.label or step.selector,
            selector=step.selector,
            required=True,
        )

    async def fill(self, ctx: ApplyContext) -> FillReport:
        """Run the recorded steps up to the Submit step, with the checks of
        :func:`fill_fields`: a sensitive field, a payment field or an identity-document
        upload is a hard stop (BF7, S4); an unknown answer parks as ``needs_answer`` and
        one below ``min_confidence`` as ``low_confidence`` (BF11); a recorded cover-letter
        upload with no cover letter for this job asks for one instead of looking like a
        broken selector. A step the page refuses parks as ``selector_broken``."""
        progress = FillProgress()
        for step in self.steps:
            if step.kind == "submit":
                return report_from(progress, ready=True)
            if step.kind == "goto":
                await ctx.session.goto(step.url)
                continue
            request = await self._step_request(ctx, step, progress)
            if request is None:
                return report_from(progress, ready=False)
            output = await act(ctx, request)
            if not output.ok:
                progress.park = ParkInfo(
                    reason=ParkReason.SELECTOR_BROKEN, detail=output.detail[:300], step="fill"
                )
                return report_from(progress, ready=False)
            progress.filled += 1
        return report_from(progress, ready=False)

    async def _step_request(
        self, ctx: ApplyContext, step: ScriptStep, progress: FillProgress
    ) -> ActInput | None:
        """The gated action for ``step``; None once ``progress`` says why it stops."""
        form_field = self.step_field(step)
        stop = _hard_stop(form_field)
        if stop is not None:
            progress.park = ParkInfo(
                reason=stop,
                detail=f"sensitive field: {form_field.label[:200]}",
                action="fill this field yourself or approve it",
                step="fill",
            )
            return None
        if step.kind == "upload":
            if step.artifact == UploadArtifact.COVER_LETTER.value:
                if ctx.job.cover_letter is None:
                    progress.unanswered.append(form_field.question())
                    return None
                artifact = UploadArtifact.COVER_LETTER
            else:
                artifact = UploadArtifact.RESUME
            return ActInput(target=step.selector, action=ActAction.UPLOAD, artifact=artifact)
        if step.kind in {"click", "check", "uncheck"}:
            return ActInput(target=step.selector, action=ActAction(step.kind))
        question = form_field.question()
        answer = await ctx.answers.answer(question, country=ctx.job.country)
        if answer is None:
            await note_miss(ctx, question, progress)
            return None
        if answer.confidence < self.min_confidence:
            progress.park = ParkInfo(
                reason=ParkReason.LOW_CONFIDENCE,
                detail=f"not sure how to answer: {form_field.label[:200]}",
                action="answer the question",
                step="fill",
            )
            return None
        action = ActAction.SELECT if step.kind == "select" else ActAction.TYPE
        return ActInput(target=step.selector, action=action, value=answer_text(answer.value))

    async def submit_target(self, ctx: ApplyContext) -> str | None:
        """The recorded Submit selector."""
        del ctx
        return next((s.selector for s in self.steps if s.kind == "submit"), None)
