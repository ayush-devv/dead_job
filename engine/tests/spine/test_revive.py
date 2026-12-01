"""Jobs that waited on a question the engine can answer by now run again on their own
(BF11: never a guess; once a day per job and question)."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace
from pathlib import Path

import pytest

from snoozehire.contracts.config import SnoozeHireConfig
from snoozehire.contracts.jobs import JobPosting, ParkInfo, ParkReason
from snoozehire.contracts.resume import (
    Answer,
    AnswerProvider,
    AnswerSource,
    FactBank,
    Profile,
    ScreeningQuestion,
)
from snoozehire.spine import revive as revive_module
from snoozehire.spine.revive import revive_answerable
from tests.spine.harness import Harness


@pytest.fixture
def h(
    tmp_path: Path,
    asha_config: SnoozeHireConfig,
    asha_fact_bank: FactBank,
    asha_profile: Profile,
) -> Harness:
    return Harness(tmp_path, asha_config, asha_fact_bank, asha_profile)


@pytest.fixture(autouse=True)
def _fresh_memory() -> None:
    revive_module._TRIED.clear()  # pyright: ignore[reportPrivateUsage]


class Answers:
    """Answers only the questions it knows; records every question asked."""

    def __init__(self, known: dict[str, str]) -> None:
        self.known = known
        self.asked: list[str] = []

    async def answer(
        self, question: ScreeningQuestion, *, country: str | None = None
    ) -> Answer | None:
        del country
        self.asked.append(question.text)
        value = self.known.get(question.text)
        return None if value is None else Answer(value=value, source=AnswerSource.PROFILE)


def _answers_for(answers: Answers) -> Callable[[str], AnswerProvider]:
    def provider(member_id: str) -> AnswerProvider:
        del member_id
        return answers

    return provider


async def _park(h: Harness, posting: JobPosting, question: str, reason: ParkReason) -> str:
    opp = await h.eligible(posting)
    info = ParkInfo(reason=reason, detail=f"no saved answer for: {question}", step="fill")
    await h.store.park("asha", opp.id, info)
    return opp.id


async def test_a_question_the_engine_now_answers_unparks_the_job(
    h: Harness, sample_posting: JobPosting
) -> None:
    job = await _park(h, sample_posting, "Phone country code", ParkReason.NEEDS_ANSWER)
    answers = Answers({"Phone country code": "+91"})
    services = replace(h.services(), answers=_answers_for(answers))

    assert await revive_answerable(services, "asha") == [job]
    assert (await h.state(job)).parked is None
    assert answers.asked == ["Phone country code"]


async def test_an_unanswerable_question_and_other_parks_stay(
    h: Harness, sample_posting: JobPosting
) -> None:
    other = sample_posting.model_copy(update={"title": "Platform Engineer"})
    unknown = await _park(
        h, sample_posting, "Do you hold a pilot licence?", ParkReason.NEEDS_ANSWER
    )
    captcha = await _park(h, other, "Phone country code", ParkReason.CAPTCHA)
    answers = Answers({"Phone country code": "+91"})
    services = replace(h.services(), answers=_answers_for(answers))

    assert await revive_answerable(services, "asha") == []
    assert (await h.state(unknown)).parked is not None
    assert (await h.state(captcha)).parked is not None  # only questions are revived


async def test_a_job_is_revived_once_a_day_so_it_never_loops(
    h: Harness, sample_posting: JobPosting
) -> None:
    job = await _park(h, sample_posting, "Phone country code", ParkReason.NEEDS_ANSWER)
    answers = Answers({"Phone country code": "+91"})
    services = replace(h.services(), answers=_answers_for(answers))
    assert await revive_answerable(services, "asha") == [job]
    # The rerun could not use the answer after all and asked again.
    info = ParkInfo(
        reason=ParkReason.NEEDS_ANSWER,
        detail="no saved answer for: Phone country code",
        step="fill",
    )
    await h.store.park("asha", job, info)
    assert await revive_answerable(services, "asha") == []
    assert (await h.state(job)).parked is not None


async def test_without_answers_nothing_is_revived(h: Harness, sample_posting: JobPosting) -> None:
    await _park(h, sample_posting, "Phone country code", ParkReason.NEEDS_ANSWER)
    assert await revive_answerable(h.services(), "asha") == []
