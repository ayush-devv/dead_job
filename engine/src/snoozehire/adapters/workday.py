"""Tier-1 adapter for Workday candidate portals (``*.myworkdayjobs.com``) (B1, B3, B5, A5).

Flow: "Apply" -> "Apply Manually" -> (sign in / create account) -> My Information ->
My Experience -> Application Questions -> Voluntary Disclosures -> Review -> Submit.

* Elements are found by ``data-automation-id``; generated ``input-N`` ids are not used.
* Dropdowns are ``button[aria-haspopup=listbox]`` widgets: open, then click the
  ``promptOption`` whose label matches the saved answer.
* The ``beecatcher`` honeypot stays empty.
* Sign-in uses ``fill_credential`` (the engine types the secret, SEC1); without a stored
  account the job parks with "sign in" (B5).
* Address lines and postal codes are BF7 hard stops when required.
"""

from __future__ import annotations

import asyncio
import dataclasses
import re
from typing import ClassVar

from bs4 import BeautifulSoup, Tag

from snoozehire.browser.posting import closed_notice
from snoozehire.contracts.adapters import ApplyContext
from snoozehire.contracts.errors import AdapterError, FailureKind
from snoozehire.contracts.jobs import ParkInfo, ParkReason, PortalKind
from snoozehire.contracts.resume import AnswerValue
from snoozehire.contracts.tools import ActAction, ActInput, CredentialField, FillCredentialInput

from .base import (
    FillProgress,
    MultiStepAdapter,
    act,
    answer_text,
    fill_fields,
    match_choice,
    report_from,
)
from .fields import clean_label, question_key, sensitive_reason
from .forms import (
    Choice,
    FieldKind,
    FormField,
    attr,
    find_button,
    is_hidden,
    parse_fields,
    soup_of,
    text_of,
)

__all__ = ["WorkdayAdapter"]

_AUTOMATION = "data-automation-id"


def national_digits(phone: str, code: str | None) -> str:
    """The national digits of ``phone``: its country code (``code`` when known, else a
    code set off by a space or dash) and every non-digit removed."""
    raw = phone.strip()
    if raw.startswith("+"):
        bare = re.sub(r"\D", "", raw)
        if code and bare.startswith(code):
            return bare[len(code) :]
        raw = re.sub(r"^\+\d{1,3}[\s-]+", "", raw)
    return re.sub(r"\D", "", raw)


_HOLDS: dict[str, str] = {
    "social media": "linkedin facebook twitter x instagram",
    "job board": "linkedin indeed naukri glassdoor monster",
    "online job board": "linkedin indeed naukri glassdoor monster",
    "job boards": "linkedin indeed naukri glassdoor monster",
    "website": "company website careers site",
}
"""Picker categories and the answers they usually hold ("Social Media" > "LinkedIn")."""


def _automation(tag_name: str, value: str) -> str:
    return f'css={tag_name}[{_AUTOMATION}="{value}"]'


_EMAIL_CHOOSER = "SignInWithEmailButton"
"""The "Sign in with email" button of a sign-in chooser (next to Apple, Google and
LinkedIn sign-in, which the engine never uses)."""


def _shown(soup: BeautifulSoup, css: str) -> Tag | None:
    """The first visible element matching ``css``."""
    return next((t for t in soup.select(css) if not is_hidden(t)), None)


def _password_shown(soup: BeautifulSoup) -> bool:
    return _shown(soup, f"input[{_AUTOMATION}=password]") is not None


def _chooser_shown(soup: BeautifulSoup) -> bool:
    return _shown(soup, f"[{_AUTOMATION}={_EMAIL_CHOOSER}]") is not None


def _closed_page(html: str) -> str | None:
    """The closed-job phrase of Workday's own error page ("The page you are looking for
    doesn't exist"), shown where the job page was when the posting was taken down; None
    on a job page, an apply step, a sign-in error or any other error (a transient one
    is not a closed job)."""
    soup = soup_of(html)
    if _shown(soup, f"[{_AUTOMATION}=errorContainer]") is None:
        return None
    for live in ("jobPostingPage", "applyFlowPage", "adventureButton", "signInContent"):
        if soup.select_one(f"[{_AUTOMATION}={live}]") is not None:
            return None
    return closed_notice(html, PortalKind.WORKDAY)


class WorkdayAdapter(MultiStepAdapter):
    """The ``workday`` adapter."""

    adapter_name: ClassVar[str] = "workday"
    portal_kind: ClassVar[PortalKind] = PortalKind.WORKDAY
    host_patterns: ClassVar[tuple[str, ...]] = (r"(^|\.)myworkday(jobs|site)?\.com$",)
    html_markers: ClassVar[tuple[str, ...]] = ("data-automation-id", "myworkdayjobs")
    next_selectors: ClassVar[tuple[str, ...]] = (
        "button[data-automation-id=pageFooterNextButton]:not([data-final])",
        "button[data-automation-id=bottom-navigation-next-button]",
    )
    next_pattern: ClassVar[re.Pattern[str]] = re.compile(
        r"^(save (and|&) continue|next|continue)$", re.I
    )

    load_wait_s: ClassVar[float] = 25.0
    """Seen live: after "Apply Manually" the sign-in step showed only a loading spinner
    for more than five seconds, and the job parked as "no Next or Submit control"."""
    start_wait_s: ClassVar[float] = 15.0
    """How long the job page may take to draw its Apply button (Workday renders late)."""
    _POLL_S: ClassVar[float] = 0.5

    async def prepare(self, ctx: ApplyContext) -> ParkInfo | None:
        """Press "Apply" then "Apply Manually" when the job page is shown.

        Seen live (nine jobs one night): the page was still drawing when it was read, so
        no Apply button was found, nothing was pressed and every job parked as "no Next
        or Submit control" on the job description. Each button is now waited for."""
        for automation in ("adventureButton", "applyManually"):
            if not await self._wait_for(ctx, automation):
                continue
            output = await act(
                ctx, ActInput(target=_automation("a", automation), action=ActAction.CLICK)
            )
            if not output.ok:
                await act(
                    ctx, ActInput(target=_automation("button", automation), action=ActAction.CLICK)
                )
        return None

    async def _wait_for(self, ctx: ApplyContext, automation: str) -> bool:
        """True once ``automation`` shows; False when the page instead shows a form step
        (a Next or Submit control, a sign-in form or chooser) or nothing came within
        :attr:`start_wait_s`.

        Raises :class:`AdapterError` (expired) when Workday shows its "page not found"
        page instead of the job (seen live: a taken-down posting waited out every wait
        and parked as "no Next or Submit control")."""
        waited = 0.0
        while True:
            html = await ctx.session.html()
            soup = soup_of(html)
            if soup.select_one(f"[{_AUTOMATION}={automation}]") is not None:
                return True
            closed = _closed_page(html)
            if closed is not None:
                raise AdapterError(
                    self.adapter_name,
                    FailureKind.EXPIRED,
                    f"the posting page says {closed!r} (BF1)",
                )
            if _password_shown(soup) or _chooser_shown(soup):
                return False
            if await self.submit_target(ctx) is not None or await self.next_target(ctx, html):
                return False
            if waited >= self.start_wait_s:
                return False
            await asyncio.sleep(self._POLL_S)
            waited += self._POLL_S

    async def _loaded_step(self, ctx: ApplyContext) -> str:
        """As the base, but a shown sign-in or create-account form, or a sign-in chooser,
        also counts as loaded (it has no Next or Submit control)."""
        waited = 0.0
        while True:
            html = await self.page_html(ctx)
            soup = soup_of(html)
            if _password_shown(soup) or _chooser_shown(soup):
                return html
            if await self.submit_target(ctx) is not None or await self.next_target(ctx, html):
                return html
            if waited >= self.load_wait_s:
                return html
            await asyncio.sleep(self._POLL_S)
            waited += self._POLL_S

    async def submit_target(self, ctx: ApplyContext) -> str | None:
        """The footer button reads "Submit" only on the Review step."""
        html = await ctx.session.html()
        return find_button(html, re.compile(r"^submit$", re.I))

    async def before_step(self, ctx: ApplyContext, html: str) -> ParkInfo | None:
        """Sign in with the stored portal account, if the step asks for it (B5)."""
        soup = soup_of(html)
        if not _password_shown(soup) and _chooser_shown(soup):
            opened = await self._email_sign_in(ctx)
            if opened is None:
                return ParkInfo(
                    reason=ParkReason.SELECTOR_BROKEN,
                    detail='"Sign in with email" did not open the sign-in form',
                    step="sign_in",
                )
            html, soup = opened, soup_of(opened)
        password = soup.select_one(f"input[{_AUTOMATION}=password]")
        if password is None or is_hidden(password) or attr(password, "value"):
            return None
        terms = await self._account_terms(ctx, html)
        if terms is not None:
            return terms
        email = soup.select_one(f"input[{_AUTOMATION}=email]")
        steps = (
            [(f"input[{_AUTOMATION}=email]", CredentialField.EMAIL)] if email is not None else []
        )
        steps.append((f"input[{_AUTOMATION}=password]", CredentialField.PASSWORD))
        if soup.select_one(f"input[{_AUTOMATION}=verifyPassword]") is not None:
            steps.append((f"input[{_AUTOMATION}=verifyPassword]", CredentialField.PASSWORD))
        for selector, credential in steps:
            result = await ctx.session.fill_credential(
                FillCredentialInput(target=f"css={selector}", field=credential)
            )
            if not result.ok:
                return ParkInfo(
                    reason=ParkReason.SIGN_IN_REQUIRED,
                    detail=f"Workday sign-in needed ({result.detail})",
                    action="sign in to this Workday portal, or store the account",
                    step="sign_in",
                )
        # The form's own submit (live Workday hides it under a "click_filter" overlay that
        # takes the click). Seen live: matching the text "Sign In" pressed the page
        # header's Sign In instead of Create Account, and the form was never sent.
        creating = soup.select_one(f"input[{_AUTOMATION}=verifyPassword]") is not None
        submit_id = "createAccountSubmitButton" if creating else "signInSubmitButton"
        if soup.select_one(f"[{_AUTOMATION}={submit_id}]") is not None:
            overlay = (
                f'css=div:has(> button[{_AUTOMATION}="{submit_id}"]) '
                f'> [{_AUTOMATION}="click_filter"]'
            )
            output = await act(ctx, ActInput(target=overlay, action=ActAction.CLICK))
            if not output.ok:
                await act(
                    ctx, ActInput(target=_automation("button", submit_id), action=ActAction.CLICK)
                )
            return await self._signed_in(ctx, creating=creating)
        target = find_button(
            html,
            re.compile(r"^(create account)$" if creating else r"^(sign in)$", re.I),
            scope=f"[{_AUTOMATION}=signInContent], form",
        ) or find_button(html, re.compile(r"^(sign in|create account)$", re.I))
        if target is None:
            return ParkInfo(
                reason=ParkReason.SELECTOR_BROKEN, detail="no sign-in button", step="sign_in"
            )
        await act(ctx, ActInput(target=target, action=ActAction.CLICK))
        return None

    async def _email_sign_in(self, ctx: ApplyContext) -> str | None:
        """Press "Sign in with email" on a sign-in chooser and return the page once its
        password form shows; None if it never does. Seen live: the chooser (Apple,
        Google, LinkedIn or email) has no password field, nothing was pressed and the
        job parked as "no Next or Submit control". Only the email button is pressed:
        the engine never signs in through another company's account."""
        await act(
            ctx, ActInput(target=_automation("button", _EMAIL_CHOOSER), action=ActAction.CLICK)
        )
        waited = 0.0
        while waited < self.load_wait_s:
            html = await self.page_html(ctx)
            if _password_shown(soup_of(html)):
                return html
            await asyncio.sleep(self._POLL_S)
            waited += self._POLL_S
        return None

    async def _account_terms(self, ctx: ApplyContext, html: str) -> ParkInfo | None:
        """Answer the create-account form's own checkbox ("I accept the Terms and
        Conditions", "I am 16 or older and have read the Privacy Notice"; seen live)
        from the member's answers, like any question: Workday will not create the
        account without it, and it is never ticked on the member's behalf without an
        answer. None when there is none or it is answered; else the park asking it."""
        soup = soup_of(html)
        ids = {
            attr(tag, "id")
            for tag in soup.select(f"input[{_AUTOMATION}=createAccountCheckbox]")
            if attr(tag, "id") and not is_hidden(tag)
        }
        boxes = [
            dataclasses.replace(f, required=True)
            for f in parse_fields(html)
            if f.kind is FieldKind.CHECKBOX
            and not f.checked
            and f.selector.removeprefix("css=#") in ids
        ]
        if not boxes:
            return None
        progress = FillProgress()
        await fill_fields(ctx, boxes, progress, min_confidence=self.min_confidence)
        park = report_from(progress, ready=False).park
        return None if park is None else park.model_copy(update={"step": "sign_in"})

    async def _signed_in(self, ctx: ApplyContext, *, creating: bool) -> ParkInfo | None:
        """None once the sign-in form is gone; else a sign-in park with the page's own
        error. Seen live: the form was still showing a moment after Create Account, the
        fill step typed into it again and the job parked as "no Next or Submit control"."""
        waited = 0.0
        while waited < self.load_wait_s:
            await asyncio.sleep(self._POLL_S)
            waited += self._POLL_S
            soup = soup_of(await ctx.session.html())
            password = soup.select_one(f"input[{_AUTOMATION}=password]")
            if password is None or is_hidden(password):
                return None
        soup = soup_of(await ctx.session.html())
        errors = [
            " ".join(tag.get_text(" ").split())
            for tag in soup.select(f"[role=alert], [{_AUTOMATION}=errorMessage]")
            if not is_hidden(tag) and tag.get_text(strip=True)
        ]
        action = "create account" if creating else "sign in"
        return ParkInfo(
            reason=ParkReason.SIGN_IN_REQUIRED,
            detail=f"Workday {action} did not go through: {'; '.join(errors) or 'no message'}"[
                :400
            ],
            action="sign in to this Workday portal once (or verify the account email), then retry",
            step="sign_in",
        )

    async def fields(self, ctx: ApplyContext, html: str) -> list[FormField]:
        """Native inputs of the current step (dropdown widgets are handled separately)."""
        del ctx
        soup = soup_of(html)
        pickers = {
            attr(tag, "id") for tag in soup.select("input[data-uxi-widget-type=selectinput]")
        }
        return [
            f
            for f in parse_fields(html)
            if f.kind is not FieldKind.PASSWORD
            and "beecatcher" not in f.name
            # search pickers are chosen from their list (fill_extras), never typed
            and f.selector.removeprefix("css=#") not in pickers
            # Seen live: the phone number went into the optional Extension too.
            and not (f.name == "extension" and not f.required)
        ]

    async def _dropdowns(self, ctx: ApplyContext, progress: FillProgress) -> None:
        soup = soup_of(await ctx.session.html())
        for button in soup.select("button[aria-haspopup=listbox]"):
            if is_hidden(button):
                continue
            automation = attr(button, _AUTOMATION) or attr(button, "id")
            label_tag = (
                soup.find("label", attrs={"for": attr(button, "id")})
                if attr(button, "id")
                else None
            )
            label = clean_label(
                text_of(label_tag) if isinstance(label_tag, Tag) else attr(button, "aria-label")
            )
            if not label or not automation:
                continue
            if text_of(button).lower() not in {"", "select one", "select"}:
                continue  # already answered on an earlier pass
            required = (
                label.endswith("*")
                or attr(button, "aria-required") == "true"
                or (isinstance(label_tag, Tag) and text_of(label_tag).strip().endswith("*"))
            )
            if sensitive_reason(label) is not None and required:
                progress.park = ParkInfo(
                    reason=ParkReason.SENSITIVE_FIELD, detail=label[:200], step="fill"
                )
                return
            target = (
                _automation("button", automation)
                if attr(button, _AUTOMATION)
                else f"css=#{automation}"
            )
            question = FormField(
                kind=FieldKind.SELECT, label=label, selector=target, required=required
            ).question()
            answer = await ctx.answers.answer(
                question.model_copy(update={"key": question_key(label)}), country=ctx.job.country
            )
            if answer is None:
                if required:
                    progress.unanswered.append(question)
                continue
            await act(ctx, ActInput(target=target, action=ActAction.CLICK))
            options = soup_of(await ctx.session.html()).select(f"[{_AUTOMATION}=promptOption]")
            choices = tuple(
                Choice(
                    label=attr(o, "data-automation-label") or text_of(o),
                    value=attr(o, "data-automation-label") or text_of(o),
                )
                for o in options
            )
            choice = match_choice(choices, answer.value)
            if choice is None:
                if required:
                    progress.unanswered.append(
                        question.model_copy(update={"options": [c.label for c in choices]})
                    )
                continue
            output = await act(
                ctx,
                ActInput(
                    target=f'css=[{_AUTOMATION}="promptOption"][data-automation-label="{choice.value}"]',
                    action=ActAction.CLICK,
                ),
            )
            if output.ok:
                progress.filled += 1

    async def fill_extras(self, ctx: ApplyContext, progress: FillProgress) -> None:
        """Fill the step's dropdown widgets, search pickers and the phone number's form."""
        await self._dropdowns(ctx, progress)
        if progress.park is None:
            await self._pickers(ctx, progress)
        if progress.park is None:
            await self._national_phone(ctx)

    async def _pickers(self, ctx: ApplyContext, progress: FillProgress) -> None:
        """Workday's search pickers ("How Did You Hear About Us?", "Country Phone Code"):
        a click opens the list, the answer is picked from it, going one level into a
        category when the answer sits under one ("Social Media" > "LinkedIn"). Seen live:
        the answer was typed and never picked, and the step would not advance."""
        soup = soup_of(await ctx.session.html())
        for box in soup.select("input[data-uxi-widget-type=selectinput]"):
            fid = attr(box, "id")
            if not fid or is_hidden(box):
                continue
            container = box.parent
            if container is not None and container.select_one(f"[{_AUTOMATION}=selectedItem]"):
                continue  # already chosen
            label_tag = soup.find("label", attrs={"for": fid})
            label = clean_label(text_of(label_tag) if isinstance(label_tag, Tag) else "")
            if not label:
                continue
            required = attr(box, "aria-required") == "true" or label.endswith("*")
            question = FormField(
                kind=FieldKind.SELECT, label=label, selector=f"css=#{fid}", required=required
            ).question()
            key = "phone_country_code" if fid.endswith("countryPhoneCode") else question_key(label)
            question = question.model_copy(update={"key": key})
            answer = await ctx.answers.answer(question, country=ctx.job.country)
            await act(ctx, ActInput(target=f"css=#{fid}", action=ActAction.CLICK))
            if answer is None:
                # Some answers need the choices ("India (+91)" from the contact's country):
                # ask again with the list the click opened.
                await asyncio.sleep(self._POLL_S)
                listed = [
                    attr(o, "data-automation-label") or text_of(o)
                    for o in soup_of(await ctx.session.html()).select(
                        f"[{_AUTOMATION}=promptOption]"
                    )
                    if not is_hidden(o)
                ]
                if listed:
                    question = question.model_copy(update={"options": listed})
                    answer = await ctx.answers.answer(question, country=ctx.job.country)
            if answer is None:
                if required:
                    progress.unanswered.append(question)
                continue
            if await self._pick(ctx, answer.value):
                progress.filled += 1
            elif required:
                progress.unanswered.append(question)

    async def _pick(self, ctx: ApplyContext, value: AnswerValue) -> bool:
        """Click the list option matching ``value``; open a category holding it first."""
        wanted = answer_text(value).casefold()
        for _ in range(3):  # the list, then at most two category levels
            await asyncio.sleep(self._POLL_S)
            options = [
                o
                for o in soup_of(await ctx.session.html()).select(f"[{_AUTOMATION}=promptOption]")
                if not is_hidden(o)
            ]
            choices = tuple(
                Choice(
                    label=attr(o, "data-automation-label") or text_of(o),
                    value=attr(o, "data-automation-label") or text_of(o),
                )
                for o in options
            )
            choice = match_choice(choices, value)
            if choice is None and wanted:
                # "India (+91)" for "India", or "+91" for a number's code
                choice = next(
                    (
                        c
                        for c in choices
                        if c.label.casefold().startswith(wanted)
                        or f"({wanted})" in c.label.casefold()
                    ),
                    None,
                )
            target = None
            if choice is not None:
                target = choice.value
            elif len(choices) <= 30:
                category = next(
                    (
                        c
                        for c in choices
                        if _HOLDS.get(c.label.casefold(), "")
                        and wanted in _HOLDS[c.label.casefold()]
                    ),
                    None,
                )
                target = None if category is None else category.value
                if target is None:
                    return False
                await act(
                    ctx,
                    ActInput(
                        target=f'css=[{_AUTOMATION}="promptOption"][data-automation-label="{target}"]',
                        action=ActAction.CLICK,
                    ),
                )
                continue
            if target is None:
                return False
            output = await act(
                ctx,
                ActInput(
                    target=f'css=[{_AUTOMATION}="promptOption"][data-automation-label="{target}"]',
                    action=ActAction.CLICK,
                ),
            )
            return output.ok
        return False

    async def _national_phone(self, ctx: ApplyContext) -> None:
        """With a country phone code picker on the step, the number field takes the
        national digits only (seen live: "+91 ..." was "not a valid format")."""
        soup = soup_of(await ctx.session.html())
        if soup.select_one("input#phoneNumber--countryPhoneCode") is None:
            return
        if soup.select_one("input#phoneNumber--phoneNumber") is None:
            return
        phone, code = await self._answer_text(ctx, "phone", "Phone Number"), None
        country = await self._answer_text(ctx, "phone_country_code", "Country Phone Code")
        if country:
            found = re.search(r"\+\s*(\d{1,4})", country)
            code = found.group(1) if found else None
        digits = national_digits(phone or "", code)
        if digits:
            await act(
                ctx,
                ActInput(
                    target="css=#phoneNumber--phoneNumber", action=ActAction.TYPE, value=digits
                ),
            )

    async def _answer_text(self, ctx: ApplyContext, key: str, label: str) -> str | None:
        question = FormField(
            kind=FieldKind.TEXT, label=label, selector="", required=True
        ).question()
        answer = await ctx.answers.answer(
            question.model_copy(update={"key": key}), country=ctx.job.country
        )
        return None if answer is None else answer_text(answer.value)
