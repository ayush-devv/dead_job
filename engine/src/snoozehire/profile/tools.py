"""The ``lookup_answer`` engine tool (ON8, BF10, BF11, TM2, TM9, S3).

The handler answers for the member named in the **verified job token**
(``ctx.claims.member_id``), never for anything in the tool input, so a hostile page
cannot make a run read another member's answers. No answer means
``found=False``: the run parks the job as ``needs_answer``; it never guesses. An
optional ``on_miss`` callback records the question so the member is asked once (ON8);
an optional ``on_answer`` callback records every answer given, so the browser can refuse
values a run types that no answer gave (QA1, S2).
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable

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

from .derived import source_answer
from .qa_bank import question_key

__all__ = [
    "AnswerRecorder",
    "JobSourceLookup",
    "LookupAnswerHandler",
    "MissRecorder",
    "ProviderFactory",
    "register_tools",
]

_CUT_OPTIONS = 60
"""An option list this long may have been cut short by an older page snapshot."""

type ProviderFactory = Callable[[str], Awaitable[AnswerProvider | None]]
"""Returns the answer provider of one member (or None before setup)."""

type MissRecorder = Callable[[str, ScreeningQuestion, str | None], Awaitable[None]]
"""Records an unanswered question for the member: ``(member_id, question, country)``."""

type AnswerRecorder = Callable[[ToolContext, str, AnswerValue], Awaitable[None]]
"""Records an answer handed to a run: ``(ctx, question text, value)`` (QA1)."""

type JobSourceLookup = Callable[[ToolContext], str | None]
"""Where the engine found the calling run's job (``derived.found_on``), or None."""


class LookupAnswerHandler:
    """Handler for :data:`~snoozehire.contracts.tools.ToolName.LOOKUP_ANSWER`."""

    def __init__(
        self,
        providers: ProviderFactory,
        *,
        on_miss: MissRecorder | None = None,
        on_answer: AnswerRecorder | None = None,
        found_on: JobSourceLookup | None = None,
    ) -> None:
        self._providers = providers
        self._on_miss = on_miss
        self._on_answer = on_answer
        self._found_on = found_on

    async def __call__(self, ctx: ToolContext, args: LookupAnswerInput, /) -> LookupAnswerOutput:
        """Answer ``args.question`` for the token's member only (TM2)."""
        if not ctx.claims.allows(ToolName.LOOKUP_ANSWER):
            msg = "the job token does not allow lookup_answer"
            raise ToolAuthError(msg)
        member_id = ctx.claims.member_id
        provider = await self._providers(member_id)
        answer = (
            None if provider is None else await provider.answer(args.question, country=args.country)
        )
        question = args.question
        if answer is None and provider is not None and len(question.options) >= _CUT_OPTIONS:
            # Seen live: a country list the page snapshot cut short has no "India"; the
            # member's answer, free of the cut list, is chosen by its label on the page.
            free = question.model_copy(update={"options": [], "field_type": FieldType.TEXT})
            answer = await provider.answer(free, country=args.country)
        if answer is None and self._found_on is not None:
            # "How did you hear about us?": where the engine found this job (a fact).
            value = source_answer(args.question, self._found_on(ctx))
            if value is not None:
                answer = Answer(
                    value=value,
                    source=AnswerSource.JOB,
                    question_key=args.question.key or question_key(args.question.text),
                )
        if answer is None:
            if self._on_miss is not None:
                await self._on_miss(member_id, args.question, args.country)
            return LookupAnswerOutput(found=False)
        if self._on_answer is not None:
            await self._on_answer(ctx, args.question.text, answer.value)
        return LookupAnswerOutput(found=True, answer=answer)


def register_tools(
    registry: ToolRegistry,
    providers: ProviderFactory,
    *,
    on_miss: MissRecorder | None = None,
    on_answer: AnswerRecorder | None = None,
    found_on: JobSourceLookup | None = None,
) -> None:
    """Register the resume module's tool handlers (``lookup_answer``) with the spine."""
    registry.register(
        ToolName.LOOKUP_ANSWER,
        LookupAnswerHandler(providers, on_miss=on_miss, on_answer=on_answer, found_on=found_on),
    )
