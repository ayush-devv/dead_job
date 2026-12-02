"""Tier-1 adapter for jobs that apply inside Naukri (``naukri.com/job-listings-...``).

Flow (DOM facts seen in open-source Naukri tools; no code copied, see NOTICE):

1. The job page, before anything is sent: signed out, closed, already applied, or
   "Apply on company site" only (the job moves to the employer's site, B1).
2. Naukri's "Apply" sends the application at once. It is pressed only through the
   gate's :meth:`~snoozehire.browser.services.HoldsSubmit.begin_submit` (caps, the
   submit key, interception, dry run, pacing), which holds the outcome open.
3. The recruiter's questions then come one at a time in a chat drawer. Each is answered
   from the member's saved answers; one no saved answer covers (or a sensitive one) is
   skipped with the drawer's own "Skip this question" and kept for the member to answer
   once (never a guess, BF11). The drawer runs on its own: anything that goes wrong in
   it ends the questions, never the application.
4. ``settle_submit`` records it once: ``submitted`` on Naukri's confirmation page, else
   ``unknown`` (the member checks it on Naukri; never retried, BF2, R1).

With ``naukri.enabled`` off the adapter still claims Naukri job pages and parks them,
so no such job ever falls to a model run on naukri.com.
"""

from __future__ import annotations

import asyncio
import re
from collections.abc import Callable
from typing import ClassVar

from bs4 import BeautifulSoup, Tag

from snoozehire.browser.posting import closed_notice
from snoozehire.browser.services import HoldsSubmit, RefusedUrls, is_held
from snoozehire.contracts._base import MemberId
from snoozehire.contracts.adapters import ApplyContext, ApplyOutcome, ApplyStatus, FillReport
from snoozehire.contracts.jobs import ParkInfo, ParkReason, PortalKind
from snoozehire.contracts.resume import AnswerValue, FieldType, ScreeningQuestion
from snoozehire.contracts.tools import (
    ActAction,
    ActInput,
    SubmitApplicationInput,
)
from snoozehire.profile.waiting import NotesWaiting

from .base import (
    AppliesOffsite,
    BaseFormAdapter,
    act,
    answer_text,
    match_choice,
    outcome_from_submit,
)
from .fields import question_key, sensitive_reason
from .forms import Choice, attr, is_hidden, soup_of, text_of

__all__ = ["NaukriAdapter"]

_APPLY = "css=#apply-button >> visible=true"
_COMPANY_SITE = "css=#company-site-button >> visible=true"
_SIGNED_OUT = ("#login_Layer", ".nI-gNb-log-reg", "#reg-apply-button", "#login-apply-button")
_APPLIED = ("#already-applied", ".already-applied")
_DRAWER = ".chatbot_Drawer, [id*='ChatbotContainer'], .chatbot_MessageContainer"
_BOT_MSG = ".chatbot_ListItem.botItem .botMsg"
_TEXT = "div.textArea[contenteditable]"
_RADIO = ".ssrc__label"
_CHECK = ".mcc__label"
_CHIP = ".chatbot_Chip"
_SAVE = ".sendMsg"
_SKIP = re.compile(r"^skip( this question)?$", re.IGNORECASE)
_DONE = re.compile(r"thank you for your respons", re.IGNORECASE)
_RETRY = re.compile(
    r"\b(please (enter|select|provide)|invalid|not valid|valid (answer|value))\b", re.I
)
_CLOSED_URL = re.compile(r"[?&]expJD=true", re.IGNORECASE)
_TEXT_LIMIT = 100
"""Free-text answers Naukri's drawer takes (open-source tools cut them here): a longer
saved answer is skipped, never cut short."""
_MAX_QUESTIONS = 25
_WAIT_S = 8.0
_POLL_S = 0.5


def _closed(url: str, html: str) -> str | None:
    """Why the job page says the job is closed, or None while it is open (BF1)."""
    if _CLOSED_URL.search(url):
        return "Naukri shows the job as expired"
    return closed_notice(html, PortalKind.NAUKRI)


def _visible(soup: BeautifulSoup | Tag, selector: str) -> list[Tag]:
    return [t for t in soup.select(selector) if not is_hidden(t)]


def _signed_out(soup: BeautifulSoup) -> bool:
    return any(_visible(soup, s) for s in _SIGNED_OUT)


def _applied(soup: BeautifulSoup) -> bool:
    if any(_visible(soup, s) for s in _APPLIED):
        return True
    return any(
        text_of(b).lower() == "applied" or b.has_attr("disabled")
        for b in _visible(soup, "#apply-button")
    )


class NaukriAdapter(BaseFormAdapter):
    """The ``naukri`` adapter: Naukri's own Apply and its question drawer."""

    adapter_name: ClassVar[str] = "naukri"
    portal_kind: ClassVar[PortalKind] = PortalKind.NAUKRI
    url_patterns: ClassVar[tuple[str, ...]] = (
        r"^https?://(?:www\.)?naukri\.com(?::\d+)?/(?:[^?#]*/)?job-listings-",
    )

    def __init__(self, enabled_for: Callable[[MemberId], bool] | None = None) -> None:
        self._enabled_for = enabled_for

    def _enabled(self, member_id: MemberId) -> bool:
        return True if self._enabled_for is None else self._enabled_for(member_id)

    # ------------------------------------------------------------------ before Apply

    async def fill(self, ctx: ApplyContext) -> FillReport:
        """Check the job page; nothing is filled before Naukri's Apply (it sends)."""
        if not self._enabled(ctx.job.member_id):
            return FillReport(
                park=ParkInfo(
                    reason=ParkReason.OTHER,
                    detail="applying inside Naukri is off",
                    action="sign in to Naukri in Setup, then turn on Naukri applying in Settings",
                    step="route",
                )
            )
        html = await ctx.session.html()
        if _closed(await ctx.session.current_url(), html) is not None:
            return FillReport(ready_to_submit=True)  # submit reports it closed
        soup = soup_of(html)
        park = self._page_park(soup)
        if park is not None:
            return FillReport(park=park)
        if not _visible(soup, "#apply-button") and not _applied(soup):
            if _visible(soup, "#company-site-button"):
                return FillReport(park=await self._offsite(ctx))
            return FillReport(
                park=ParkInfo(
                    reason=ParkReason.SELECTOR_BROKEN,
                    detail="no Apply button on the Naukri job page",
                    step="fill",
                )
            )
        return FillReport(ready_to_submit=True)

    def _page_park(self, soup: BeautifulSoup) -> ParkInfo | None:
        if _signed_out(soup):
            return ParkInfo(
                reason=ParkReason.SIGN_IN_REQUIRED,
                detail="not signed in to Naukri",
                action="sign in to Naukri from Setup, then resume",
                step="fill",
            )
        return None

    async def _offsite(self, ctx: ApplyContext) -> ParkInfo:
        """ "Apply on company site" only: its click sends nothing to Naukri and opens the
        employer's page, which the gate refuses to load here; the job moves there (B1)."""
        session = ctx.session
        before = list(session.refused_urls) if isinstance(session, RefusedUrls) else []
        output = await act(ctx, ActInput(target=_COMPANY_SITE, action=ActAction.CLICK))
        after = list(session.refused_urls) if isinstance(session, RefusedUrls) else []
        fresh = [u for u in after if u not in before]
        if fresh:
            raise AppliesOffsite(fresh[-1])
        return ParkInfo(
            reason=ParkReason.UNKNOWN_PORTAL,
            detail=f"the job applies on the company's site; its link did not open "
            f"({output.detail[:120] or 'no page'})",
            action="apply on the company's site by hand",
            step="route",
        )

    # ------------------------------------------------------------------ Apply

    async def submit(self, ctx: ApplyContext) -> ApplyOutcome:
        """Press Apply (it sends), answer the drawer, record the outcome once."""
        html = await ctx.session.html()
        url = await ctx.session.current_url()
        soup = soup_of(html)
        closed = _closed(url, html)
        if closed is not None:
            return ApplyOutcome(status=ApplyStatus.CLOSED, reason=closed)
        if _applied(soup):
            return ApplyOutcome(
                status=ApplyStatus.PARKED,
                reason="Naukri shows this job as applied already",
                park=ParkInfo(
                    reason=ParkReason.OTHER,
                    detail="Naukri shows this job as applied already",
                    action="check it on Naukri, then mark it submitted or skip it",
                    step="submit",
                ),
            )
        park = self._page_park(soup)
        if park is not None:
            return ApplyOutcome(status=ApplyStatus.PARKED, reason=park.detail, park=park)
        session = ctx.session
        request = SubmitApplicationInput(target=_APPLY)
        if not isinstance(session, HoldsSubmit):
            return outcome_from_submit(await session.submit_application(request))
        pressed = await session.begin_submit(request)
        if not is_held(pressed):
            return outcome_from_submit(pressed)
        skipped: list[str] = []
        stop = ""
        try:
            stop = await self._answer_drawer(ctx, skipped)
        except Exception as exc:  # after the press: settle, never park (BF2, R1)
            stop = f"stopped answering the questions ({type(exc).__name__})"
        settled = await session.settle_submit()
        return _with_notes(outcome_from_submit(settled), skipped, stop)

    # ------------------------------------------------------------------ the drawer

    async def _answer_drawer(self, ctx: ApplyContext, skipped: list[str]) -> str:
        """Answer the recruiter's questions until the drawer is done; returns why it
        stopped early ('' when it ran to the end)."""
        asked: list[str] = []
        for _ in range(_MAX_QUESTIONS):
            soup = soup_of(await ctx.session.html())
            drawer = soup.select_one(_DRAWER)
            if drawer is None:
                return ""
            messages = [text_of(m) for m in drawer.select(_BOT_MSG)]
            question = messages[-1] if messages else ""
            if not question or _DONE.search(question):
                return ""
            # The site did not take the last answer: it asks the same again, or says so
            # right after it ("Please enter a valid number"). Then the question waiting
            # for the member is the one answered, not the site's remark. A first question
            # worded "Please enter ..." is still answered like any other.
            repeated = question in asked
            remark = (
                bool(asked)
                and len(messages) >= 2
                and messages[-2] == asked[-1]
                and bool(_RETRY.search(question))
            )
            waiting = asked[-1] if remark else question
            asked.append(question)
            if not repeated and await self._answer(ctx, drawer, question):
                await self._wait_next(ctx, len(messages))
                continue
            if not await self._skip(ctx, drawer, waiting, skipped, len(messages)):
                if waiting not in skipped:
                    await self._note(ctx, waiting)
                    skipped.append(waiting)
                return f"no saved answer and no Skip for: {waiting[:120]}"
        return "too many questions"

    async def _answer(self, ctx: ApplyContext, drawer: Tag, question: str) -> bool:
        """Answer ``question`` from the member's saved answers; False when there is no
        answer to give (none saved, sensitive, too long, or no option matches)."""
        if sensitive_reason(question) is not None:
            return False
        radios = [text_of(t) for t in _visible(drawer, _RADIO)]
        checks = [text_of(t) for t in _visible(drawer, _CHECK)]
        chips = [text_of(t) for t in _visible(drawer, _CHIP) if not _SKIP.match(text_of(t))]
        typed = _visible(drawer, _TEXT)
        if radios:
            kind, options = FieldType.RADIO, radios
        elif checks:
            kind, options = FieldType.MULTISELECT, checks
        elif chips:
            kind, options = FieldType.RADIO, chips
        elif typed:
            kind, options = FieldType.TEXT, []
        else:
            return False  # a date or another input this adapter does not fill
        asked = ScreeningQuestion(
            text=question[:2000],
            key=question_key(question),
            field_type=kind,
            options=options,
            required=True,
            max_length=_TEXT_LIMIT if kind is FieldType.TEXT else None,
        )
        answer = await ctx.answers.answer(asked, country=ctx.job.country)
        if answer is None or answer.confidence < self.min_confidence:
            return False
        if radios or chips:
            return await self._click_option(
                ctx, _RADIO if radios else _CHIP, options, answer.value, save=bool(radios)
            )
        if checks:
            return await self._tick(ctx, checks, answer.value)
        text = " ".join(answer_text(answer.value).split())
        if not text or len(text) > _TEXT_LIMIT:
            return False
        typed_out = await act(
            ctx, ActInput(target=f"css={_TEXT} >> visible=true", action=ActAction.TYPE, value=text)
        )
        return typed_out.ok and await self._save(ctx)

    async def _click_option(
        self,
        ctx: ApplyContext,
        selector: str,
        options: list[str],
        value: AnswerValue,
        *,
        save: bool,
    ) -> bool:
        index = _option_index(options, value)
        if index is None:
            return False
        out = await act(
            ctx,
            ActInput(
                target=f"css={selector} >> visible=true >> nth={index}", action=ActAction.CLICK
            ),
        )
        if not out.ok:
            return False
        return await self._save(ctx) if save else True

    async def _tick(self, ctx: ApplyContext, options: list[str], value: AnswerValue) -> bool:
        wanted = value if isinstance(value, list) else re.split(r"\s*[,;]\s*", answer_text(value))
        indexes = [_option_index(options, w) for w in wanted if w.strip()]
        if not indexes or any(i is None for i in indexes):
            return False
        for index in indexes:
            out = await act(
                ctx,
                ActInput(
                    target=f"css={_CHECK} >> visible=true >> nth={index}", action=ActAction.CLICK
                ),
            )
            if not out.ok:
                return False
        return await self._save(ctx)

    async def _save(self, ctx: ApplyContext) -> bool:
        """Press the drawer's Save once it is enabled (it is not a Submit: the
        application went out at Apply)."""
        soup = soup_of(await ctx.session.html())
        buttons = _visible(soup, _SAVE)
        if not buttons:
            return True  # some answers (a chip) send themselves
        button = buttons[-1]
        classes = attr(button, "class").split()
        if "disabled" in classes or attr(button, "aria-disabled") == "true":
            return False
        out = await act(
            ctx, ActInput(target=f"css={_SAVE} >> visible=true", action=ActAction.CLICK)
        )
        return out.ok

    async def _skip(
        self, ctx: ApplyContext, drawer: Tag, question: str, skipped: list[str], count: int
    ) -> bool:
        """Press "Skip this question" when the drawer offers it; keep the question for
        the member (ON8). False when there is no Skip."""
        chips = [text_of(t) for t in _visible(drawer, _CHIP)]
        index = next((i for i, c in enumerate(chips) if _SKIP.match(c)), None)
        if index is None:
            return False
        out = await act(
            ctx,
            ActInput(target=f"css={_CHIP} >> visible=true >> nth={index}", action=ActAction.CLICK),
        )
        if not out.ok:
            return False
        if question not in skipped:
            await self._note(ctx, question)
            skipped.append(question)
        await self._wait_next(ctx, count)
        return True

    async def _note(self, ctx: ApplyContext, question: str) -> None:
        if isinstance(ctx.answers, NotesWaiting):
            posting = ctx.job.posting
            where = f"{posting.company}: {posting.title} (Naukri)"
            await ctx.answers.note_waiting(ScreeningQuestion(text=question[:2000]), where)

    async def _wait_next(self, ctx: ApplyContext, count: int) -> None:
        """Wait until the drawer asks its next question, closes or the page moves on."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + _WAIT_S
        while loop.time() < deadline:
            soup = soup_of(await ctx.session.html())
            drawer = soup.select_one(_DRAWER)
            if drawer is None or len(drawer.select(_BOT_MSG)) > count:
                return
            await asyncio.sleep(_POLL_S)


def _option_index(options: list[str], value: AnswerValue) -> int | None:
    """The index of the option the answer names, by the rules every form uses."""
    choices = [Choice(label=o, value=o, selector="") for o in options]
    choice = match_choice(choices, value)
    if choice is None:
        return None
    return options.index(choice.label)


def _with_notes(outcome: ApplyOutcome, skipped: list[str], stop: str) -> ApplyOutcome:
    notes: list[str] = []
    if skipped:
        listed = "; ".join(q[:120] for q in skipped)
        notes.append(f"skipped {len(skipped)} question(s), waiting for your answer: {listed}")
    if stop:
        notes.append(stop)
    if not notes:
        return outcome
    reason = "; ".join(filter(None, [outcome.reason, *notes]))
    return outcome.model_copy(update={"reason": reason[:1000]})
