"""BF2, R1 through the real gated session: a "Thanks for applying!" footer on the form
page never turns an unconfirmed submit into ``submitted``.

The tier-1 executor drives a small form adapter on a real Chromium page. The submit
posts back to the same footer page, so the gate sees no *new* confirmation and answers
``unknown``; the executor must keep that (the key stays ``uncertain`` and the job goes to
a re-check) instead of letting the adapter's page check upgrade it.
"""

from __future__ import annotations

from collections.abc import AsyncGenerator
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from typing import ClassVar

import pytest

from snoozehire.adapters.base import BaseFormAdapter
from snoozehire.browser.session import GatedSession
from snoozehire.contracts.adapters import ApplyContext, ApplyJob, ApplySession, ApplyStatus
from snoozehire.contracts.driver import BrainDriver, StepResult, StepSpec
from snoozehire.contracts.policy import IdempotencyKey, SideEffectOutcome
from snoozehire.spine.apply import AdapterApplyExecutor
from tests.browser.conftest import ASHA_ANSWERS, Harness
from tests.browser.helpers import MEMBER
from tests.contracts.fakes import StaticAnswerProvider

pytestmark = pytest.mark.slow

KEY = IdempotencyKey.for_submit(MEMBER, "opp-1").value


class FooterFormAdapter(BaseFormAdapter):
    """A one-page adapter for the footer fixture form."""

    adapter_name: ClassVar[str] = "footer-form"
    url_patterns: ClassVar[tuple[str, ...]] = (r"footer_apply",)
    form_scope: ClassVar[str | None] = "#apply"
    submit_selectors: ClassVar[tuple[str, ...]] = ("#final",)


class _OneSession:
    def __init__(self, session: GatedSession) -> None:
        self._session = session

    def open(self, job: ApplyJob) -> AbstractAsyncContextManager[ApplySession]:
        del job
        return self._open()

    @asynccontextmanager
    async def _open(self) -> AsyncGenerator[ApplySession]:
        yield self._session


class _NoDriver:
    @property
    def name(self) -> str:
        return "none"

    async def run(self, spec: StepSpec) -> StepResult:
        msg = "tier 1 must not call a model"
        raise AssertionError(msg)


NO_DRIVER: BrainDriver = _NoDriver()


async def test_footer_page_submit_stays_unknown_through_the_executor(harness: Harness) -> None:
    harness.site.state.post_routes["/footer-submit"] = "/pages/footer_apply.html"
    session = await harness.open("pages/footer_apply.html")
    executor = AdapterApplyExecutor(
        [FooterFormAdapter()],
        _OneSession(session),
        lambda member: StaticAnswerProvider(ASHA_ANSWERS),
        harness.policy,
    )
    outcome = await executor.apply(session.job, driver=NO_DRIVER)

    assert outcome.status is ApplyStatus.UNKNOWN, outcome
    assert session.submit_status is ApplyStatus.UNKNOWN
    assert harness.policy.keys[KEY] is SideEffectOutcome.UNCERTAIN
    # Exactly one press reached the portal; nothing was counted as sent.
    assert len(harness.site.state.posts("/footer-submit")) == 1
    assert not any(c == "submitted" for c, _ in harness.events.calls)
    # The adapter's own page check agrees: the gate saw no new confirmation.
    ctx = ApplyContext(
        job=session.job,
        session=session,
        answers=StaticAnswerProvider(ASHA_ANSWERS),
        policy=harness.policy,
    )
    assert (await FooterFormAdapter().verify(ctx)).status is ApplyStatus.UNKNOWN
