"""Screening answers for apply runs, from the resume module's stores (ON3, ON8, BF10, BF11).

The tier-1 apply executor asks for a member's :class:`AnswerProvider` synchronously, so
:class:`StoredAnswerProvider` loads the profile, Q&A bank and fact bank on the first
question. ``lookup_answer`` (tier 2) gets the same provider through
:meth:`AnswerProviders.lookup`. A question nobody can answer returns None: the caller
parks the job, it never guesses (BF11).
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Sequence

from snoozehire.contracts._base import MemberId
from snoozehire.contracts.resume import (
    Answer,
    AnswerProvider,
    FactBankProvider,
    FieldType,
    ProfileSource,
    QaEntry,
    ScreeningQuestion,
)
from snoozehire.profile import (
    FileQaBankStore,
    ProfileAnswerProvider,
    WaitingQuestions,
    question_key,
)
from snoozehire.profile.slots import SlotResolver

__all__ = ["AnswerProviders", "FileWaitingAnswers", "StoredAnswerProvider"]

_CHOICE_FIELDS = frozenset({FieldType.SELECT, FieldType.RADIO, FieldType.MULTISELECT})


class StoredAnswerProvider:
    """One member's :class:`AnswerProvider`, read from the stores on first use."""

    def __init__(
        self,
        member_id: MemberId,
        *,
        profiles: ProfileSource,
        qa_banks: FileQaBankStore,
        fact_banks: FactBankProvider,
        target_cities: Sequence[str] = (),
        resolver: SlotResolver | None = None,
    ) -> None:
        self.member_id = member_id
        self._profiles = profiles
        self._qa_banks = qa_banks
        self._fact_banks = fact_banks
        self._target_cities = tuple(target_cities)
        self._resolver = resolver
        self._resolved: dict[tuple[object, ...], Answer | None] = {}
        self._waiting = WaitingQuestions(qa_banks.root)
        self._provider: ProfileAnswerProvider | None = None
        self._loaded = False
        self._lock = asyncio.Lock()

    async def provider(self) -> ProfileAnswerProvider | None:
        """The member's provider, or None before the setup wizard saved a profile."""
        async with self._lock:
            if not self._loaded:
                profile = await self._profiles.latest(self.member_id)
                if profile is not None:
                    self._provider = ProfileAnswerProvider(
                        profile,
                        self._qa_banks.load(self.member_id),
                        fact_bank=await self._fact_banks.latest(self.member_id),
                        target_cities=self._target_cities,
                    )
                self._loaded = True
        return self._provider

    async def answer(
        self, question: ScreeningQuestion, *, country: str | None = None
    ) -> Answer | None:
        """See :class:`AnswerProvider`; None parks the job as ``needs_answer``.

        With a ``resolver`` (apply runs only, never the revive scan), a **required**
        question the saved answers and profile rules miss goes through the same model
        steps as ``lookup_answer`` (ADR-0012: a new wording of a saved answer, a
        preference, or an answer the member's facts give) before the job parks. A choice
        field whose options are not known yet is not sent: the adapter asks again with
        them. Each question is resolved once per job."""
        provider = await self.provider()
        if provider is None:
            return None
        answer = await provider.answer(question, country=country)
        if answer is not None or self._resolver is None or not question.required:
            return answer
        if question.field_type in _CHOICE_FIELDS and not question.options:
            return None
        key = (question_key(question.text), question.field_type, tuple(question.options), country)
        if key not in self._resolved:
            self._resolved[key] = await self._resolver.resolve(
                provider, question, member_id=self.member_id, country=country
            )
        return self._resolved[key]

    async def unmatched(
        self, question: ScreeningQuestion, *, country: str | None = None
    ) -> str | None:
        """The member's saved answer to ``question`` when it fits none of its options
        (``ExplainsMisses``: the park then says so)."""
        provider = await self.provider()
        return None if provider is None else provider.unmatched(question, country=country)

    async def note_waiting(self, question: ScreeningQuestion, where: str) -> None:
        """Keep a question a site asked after sending the application (Naukri's drawer)
        that no saved answer covered: the member answers it once in the console (ON8)."""
        await asyncio.to_thread(self._waiting.add, self.member_id, question.text, where)


class FileWaitingAnswers:
    """The console's waiting questions (``WaitingAnswers``): questions a site asked after
    the application went out (Naukri) that no saved answer covered (ON8)."""

    def __init__(self, qa_banks: FileQaBankStore) -> None:
        self._qa_banks = qa_banks
        self._waiting = WaitingQuestions(qa_banks.root)

    async def waiting(self, member_id: MemberId) -> list[tuple[str, str]]:
        """Each waiting question with where it was asked, newest first."""
        items = await asyncio.to_thread(self._waiting.load, member_id)
        return [(w.question, w.where) for w in items]

    async def answer(self, member_id: MemberId, question: str, answer: str) -> bool:
        """Save ``answer`` to the Q&A bank (replacing a saved one: the member just
        answered this very question), then drop the question; False when it was not
        waiting."""

        def save() -> bool:
            key = question_key(question)
            if not any(question_key(w.question) == key for w in self._waiting.load(member_id)):
                return False
            bank = self._qa_banks.load(member_id)
            bank.add(question, answer, overwrite=True)
            self._qa_banks.save(bank)
            self._waiting.remove(member_id, question)
            return True

        return await asyncio.to_thread(save)


class AnswerProviders:
    """Builds answer providers for the adapter executor and the ``lookup_answer`` tool."""

    def __init__(
        self,
        *,
        profiles: ProfileSource,
        qa_banks: FileQaBankStore,
        fact_banks: FactBankProvider,
        target_cities: Callable[[MemberId], Sequence[str]] | None = None,
    ) -> None:
        self._profiles = profiles
        self._qa_banks = qa_banks
        self._fact_banks = fact_banks
        self._target_cities = target_cities
        self.resolver: SlotResolver | None = None
        """The model steps a missed question goes through on apply runs (ADR-0012); set
        once the brain driver exists."""

    def for_member(self, member_id: MemberId) -> StoredAnswerProvider:
        """A fresh provider per job, so answers saved meanwhile are seen (ON8). Saved
        answers and profile rules only: no model call (the revive scan uses it)."""
        return StoredAnswerProvider(
            member_id,
            profiles=self._profiles,
            qa_banks=self._qa_banks,
            fact_banks=self._fact_banks,
            target_cities=self._target_cities(member_id) if self._target_cities else (),
        )

    def for_apply(self, member_id: MemberId) -> StoredAnswerProvider:
        """The tier-1 adapters' provider: :meth:`for_member` plus :attr:`resolver`, so a
        required question the member's data answers does not park the job."""
        return StoredAnswerProvider(
            member_id,
            profiles=self._profiles,
            qa_banks=self._qa_banks,
            fact_banks=self._fact_banks,
            target_cities=self._target_cities(member_id) if self._target_cities else (),
            resolver=self.resolver,
        )

    async def lookup(self, member_id: MemberId) -> AnswerProvider | None:
        """The ``lookup_answer`` provider factory (``snoozehire.profile.register_tools``)."""
        return await self.for_member(member_id).provider()

    async def save_learned(self, member_id: MemberId, entry: QaEntry) -> None:
        """Add an entry ``lookup_answer`` learnt (a wording alias or an AI-chosen
        preference, ADR-0012) to the member's stored Q&A bank; one already saved for the
        key is kept, never replaced (BF10)."""

        def save() -> None:
            bank = self._qa_banks.load(member_id)
            if bank.insert(entry):
                self._qa_banks.save(bank)

        await asyncio.to_thread(save)
