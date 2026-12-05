"""The ``lookup_answer`` engine tool (ON8, BF10, BF11, TM2, TM9, S3).

The handler answers for the member named in the **verified job token**
(``ctx.claims.member_id``), never for anything in the tool input, so a hostile page
cannot make a run read another member's answers. No answer means
``found=False``: the run parks the job as ``needs_answer``; it never guesses. An
optional ``on_miss`` callback records the question so the member is asked once (ON8);
an optional ``on_answer`` callback records every answer given, so the browser can refuse
values a run types that no answer gave (QA1, S2). An optional ``field_choices``
callback hands over a dropdown's options from the run's own page snapshot when the
question names the dropdown by its ref but leaves its options out.

A question that names the employer ("Where did you hear about <Company>?") is also tried
with the name read as "the company" (``job_company``). When nothing answers, an optional
:class:`~snoozehire.profile.slots.SlotResolver` maps the wording to one of the member's
existing answers, or, for a preference question only, lets the model choose an answer
that is saved for the member's review (ADR-0012), or reads the answer from the member's
fact bank (the checked fact step, ADR-0012 point 8). Either way the answer is recorded
like any other, so the browser accepts it (QA1); a fact the member's data does not give
still parks.
"""

from __future__ import annotations

import re
from collections.abc import Awaitable, Callable, Iterator

from snoozehire.contracts.errors import ToolAuthError
from snoozehire.contracts.resume import (
    Answer,
    AnswerProvider,
    AnswerSource,
    AnswerValue,
    FieldType,
    ScreeningQuestion,
)
from snoozehire.contracts.tools import (
    LookupAnswerInput,
    LookupAnswerOutput,
    ToolContext,
    ToolName,
    ToolRegistry,
)

from .answers import ProfileAnswerProvider
from .derived import plain_question, source_answer
from .qa_bank import generic_wording, question_key
from .slots import SlotResolver

__all__ = [
    "AnswerRecorder",
    "FieldChoices",
    "JobSourceLookup",
    "LookupAnswerHandler",
    "MissRecorder",
    "ProviderFactory",
    "register_tools",
]

_CUT_OPTIONS = 60
"""An option list this long may have been cut short by an older page snapshot."""

_CHOICE_FIELDS = frozenset({FieldType.SELECT, FieldType.RADIO, FieldType.MULTISELECT})
_PLACEHOLDER = re.compile(
    r"^[\W_]*(?:(?:please\s+)?(?:select|choose)\b.*|"
    r"(?:no|nothing|none|not)\s+(?:selection|selected|chosen))?[\W_]*$",
    re.IGNORECASE,
)
"""An option that only asks for a choice: "- Select -", "Please select", "--", and
SuccessFactors' "No Selection" (seen live: a run sent it as the only option of a
"Currency" list whose options load when opened, and the answer was not found)."""

type ProviderFactory = Callable[[str], Awaitable[AnswerProvider | None]]
"""Returns the answer provider of one member (or None before setup)."""

type MissRecorder = Callable[[str, ScreeningQuestion, str | None], Awaitable[None]]
"""Records an unanswered question for the member: ``(member_id, question, country)``."""

type AnswerRecorder = Callable[[ToolContext, str, AnswerValue], Awaitable[None]]
"""Records an answer handed to a run: ``(ctx, question text, value)`` (QA1)."""

type JobSourceLookup = Callable[[ToolContext], str | None]
"""Where the engine found the calling run's job (``derived.found_on``), or None."""

type FieldChoices = Callable[[ToolContext, str], tuple[str, list[str]] | None]
"""The label and options the calling run's page last showed for an element ref."""


def _has_choices(question: ScreeningQuestion) -> bool:
    return any(not _PLACEHOLDER.match(o.strip()) for o in question.options)


class LookupAnswerHandler:
    """Handler for :data:`~snoozehire.contracts.tools.ToolName.LOOKUP_ANSWER`."""

    def __init__(
        self,
        providers: ProviderFactory,
        *,
        on_miss: MissRecorder | None = None,
        on_answer: AnswerRecorder | None = None,
        found_on: JobSourceLookup | None = None,
        field_choices: FieldChoices | None = None,
        job_country: JobSourceLookup | None = None,
        job_company: JobSourceLookup | None = None,
        resolver: SlotResolver | None = None,
    ) -> None:
        self._providers = providers
        self._job_company = job_company
        self._resolver = resolver
        self._on_miss = on_miss
        self._on_answer = on_answer
        self._found_on = found_on
        self._field_choices = field_choices
        self._job_country = job_country

    async def __call__(self, ctx: ToolContext, args: LookupAnswerInput, /) -> LookupAnswerOutput:
        """Answer ``args.question`` for the token's member only (TM2)."""
        if not ctx.claims.allows(ToolName.LOOKUP_ANSWER):
            msg = "the job token does not allow lookup_answer"
            raise ToolAuthError(msg)
        member_id = ctx.claims.member_id
        provider = await self._providers(member_id)
        question = plain_question(args.question)
        # The job's country as the engine recorded it, before the model's word (S3). Seen
        # live: a work-rights answer saved for India was missed on an India job.
        known = self._job_country(ctx) if self._job_country is not None else None
        country = known or args.country
        wordings = [question]
        company = self._job_company(ctx) if self._job_company is not None else None
        generic = generic_wording(question.text, company)
        if generic != question.text:
            # "Where did you hear about <Company>?" also as "... about the company?".
            wordings.append(question.model_copy(update={"text": generic, "key": ""}))
        answer: Answer | None = None
        richest = question
        if provider is not None:
            for attempt in (a for w in wordings for a in self._attempts(ctx, w)):
                if attempt.field_type is question.field_type and len(attempt.options) > len(
                    richest.options
                ):
                    richest = attempt.model_copy(update={"text": question.text})
                answer = await provider.answer(attempt, country=country)
                if answer is not None:
                    break
        if answer is None and self._found_on is not None:
            # "How did you hear about us?": where the engine found this job (a fact).
            value = source_answer(question, self._found_on(ctx))
            if value is not None:
                answer = Answer(
                    value=value,
                    source=AnswerSource.JOB,
                    question_key=question.key or question_key(question.text),
                )
        if (
            answer is None
            and self._resolver is not None
            and isinstance(provider, ProfileAnswerProvider)
        ):
            # A new wording of a saved answer, or a preference the model may choose
            # (ADR-0012); a fact nobody saved still returns nothing.
            answer = await self._resolver.resolve(
                provider,
                richest,
                member_id=member_id,
                opportunity_id=ctx.claims.opportunity_id,
                country=country,
            )
        if answer is None:
            if self._on_miss is not None:
                await self._on_miss(member_id, args.question, args.country)
            return LookupAnswerOutput(found=False)
        if self._on_answer is not None:
            await self._on_answer(ctx, args.question.text, answer.value)
        return LookupAnswerOutput(found=True, answer=answer)

    def _attempts(
        self, ctx: ToolContext, question: ScreeningQuestion
    ) -> Iterator[ScreeningQuestion]:
        """The question as asked, then (each only when the one before found nothing):

        * a dropdown asked about by its ref without its options (seen live: the model
          sent "Country/Region of Residence" as a select with ``target`` and no options):
          with the options the run's page showed, under the model's wording and then
          under the page's own label;
        * a dropdown whose options are still unknown (a custom list that renders only
          when opened) or long enough to have been cut short: as free text, so the
          member's answer is chosen by its label on the page or refused there.
        """
        yield question
        if question.field_type in _CHOICE_FIELDS and not _has_choices(question):
            shown = self._shown(ctx, question.target)
            if shown is not None:
                label, options = shown
                question = question.model_copy(update={"options": options})
                yield question
                relabelled = plain_question(question.model_copy(update={"text": label}))
                if label.strip() and relabelled.text != question.text:
                    yield relabelled
        unknown = question.field_type in _CHOICE_FIELDS and not _has_choices(question)
        if unknown or len(question.options) >= _CUT_OPTIONS:
            yield question.model_copy(update={"options": [], "field_type": FieldType.TEXT})

    def _shown(self, ctx: ToolContext, target: str | None) -> tuple[str, list[str]] | None:
        if self._field_choices is None or not target:
            return None
        shown = self._field_choices(ctx, target)
        if shown is None or not any(not _PLACEHOLDER.match(o.strip()) for o in shown[1]):
            return None
        return shown


def register_tools(
    registry: ToolRegistry,
    providers: ProviderFactory,
    *,
    on_miss: MissRecorder | None = None,
    on_answer: AnswerRecorder | None = None,
    found_on: JobSourceLookup | None = None,
    field_choices: FieldChoices | None = None,
    job_country: JobSourceLookup | None = None,
    job_company: JobSourceLookup | None = None,
    resolver: SlotResolver | None = None,
) -> None:
    """Register the resume module's tool handlers (``lookup_answer``) with the spine."""
    registry.register(
        ToolName.LOOKUP_ANSWER,
        LookupAnswerHandler(
            providers,
            on_miss=on_miss,
            on_answer=on_answer,
            found_on=found_on,
            field_choices=field_choices,
            job_country=job_country,
            job_company=job_company,
            resolver=resolver,
        ),
    )
