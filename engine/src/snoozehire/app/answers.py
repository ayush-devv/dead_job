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

__all__ = ["AnswerProviders", "FileWaitingAnswers", "StoredAnswerProvider"]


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
    ) -> None:
        self.member_id = member_id
        self._profiles = profiles
        self._qa_banks = qa_banks
        self._fact_banks = fact_banks
        self._target_cities = tuple(target_cities)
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
        """See :class:`AnswerProvider`; None parks the job as ``needs_answer``."""
        provider = await self.provider()
        return None if provider is None else await provider.answer(question, country=country)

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

    def for_member(self, member_id: MemberId) -> StoredAnswerProvider:
        """A fresh provider per job, so answers saved meanwhile are seen (ON8)."""
        return StoredAnswerProvider(
            member_id,
            profiles=self._profiles,
            qa_banks=self._qa_banks,
            fact_banks=self._fact_banks,
            target_cities=self._target_cities(member_id) if self._target_cities else (),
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
