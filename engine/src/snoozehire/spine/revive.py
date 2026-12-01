"""Jobs that waited on a question the engine can answer by now run again on their own.

A job parks as ``needs_answer`` when no saved answer gives a required field. That can
change without the member answering: a fixed bug (the country-code select whose
options were cut short), an answer the member saved for another job, or a profile
edit. Before each apply run, every such job whose question the member's own answers
can now give is unparked, so the run picks it up; it never guesses (BF11): the answer
comes from the same provider the form filling uses, and the field and its options are
read again from the page.

Each job and question is tried once a day at most (kept in memory), so an answer that
still does not fit the real field asks the member again instead of looping.
"""

from __future__ import annotations

import logging
from datetime import date

from snoozehire.adapters.base import needs_answer_question
from snoozehire.contracts._base import MemberId, OpportunityId
from snoozehire.contracts.jobs import LifecycleState, ParkReason
from snoozehire.contracts.resume import ScreeningQuestion

from .services import JobServices

__all__ = ["revive_answerable"]

_log = logging.getLogger(__name__)

_TRIED: dict[tuple[str, str, str], date] = {}
"""(member, job, question) -> the day it was last revived."""


async def revive_answerable(services: JobServices, member_id: MemberId) -> list[OpportunityId]:
    """Unpark the member's ``needs_answer`` jobs whose question their answers now give;
    returns the jobs unparked. Never raises: a failure leaves the job parked."""
    answers = services.answers
    if answers is None:
        return []
    today = services.clock().date()
    revived: list[OpportunityId] = []
    try:
        parked = await services.store.list_for_member(
            member_id,
            states=[LifecycleState.SCREENED_ELIGIBLE, LifecycleState.PREPARED],
            parked=True,
            limit=200,
        )
    except Exception:
        _log.warning("could not list parked jobs to revive", exc_info=True)
        return []
    for opp in parked:
        info = opp.parked
        if info is None or info.reason is not ParkReason.NEEDS_ANSWER:
            continue
        text = needs_answer_question(info.detail)
        if not text:
            continue
        key = (member_id, opp.id, text.casefold())
        if _TRIED.get(key) == today:
            continue
        country = next((loc.country for loc in opp.posting.locations if loc.country), None)
        try:
            answer = await answers(member_id).answer(
                ScreeningQuestion(text=text[:2000]), country=country
            )
        except Exception:
            _log.warning("could not check the parked question of %s", opp.id, exc_info=True)
            continue
        if answer is None:
            continue
        _TRIED[key] = today
        try:
            await services.store.unpark(
                member_id, opp.id, resolution=f"the engine can now answer: {text[:120]}"
            )
        except Exception:
            _log.warning("could not unpark %s", opp.id, exc_info=True)
            continue
        _log.info("revived %s: its question can now be answered", opp.id)
        revived.append(opp.id)
    for stale in [k for k, day in _TRIED.items() if day != today]:
        del _TRIED[stale]
    return revived
