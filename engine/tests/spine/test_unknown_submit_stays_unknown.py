"""BF2, R1: an ``unknown`` submit is never upgraded to ``submitted`` by a page check.

A "Thank you for applying!" footer on the form page itself is not a confirmation. The
gate already waited for a *new* confirmation after its press; when none came, the job is
``unknown`` and parked for a re-check, whatever the adapter's ``verify`` reads on the page.
"""

from __future__ import annotations

import pytest

from snoozehire.adapters import LeverAdapter
from snoozehire.contracts.adapters import ApplyContext, ApplyJob, ApplyOutcome, ApplyStatus
from snoozehire.contracts.driver import BrainDriver, StepResult, StepSpec
from snoozehire.contracts.jobs import JobPosting, PortalKind
from snoozehire.contracts.policy import IdempotencyKey
from snoozehire.contracts.resume import OutputFormat, ResumeArtifact
from snoozehire.contracts.tools import SubmitApplicationOutput, SubmitStatus
from snoozehire.spine.apply import AdapterApplyExecutor, RecordingSession, allowed_hosts
from tests.contracts.fakes import InMemoryPolicy, StaticAnswerProvider
from tests.spine.browser_fakes import FakeAdapter, FakeSession, FakeSessions

APPLY_URL = "https://jobs.lever.co/acme/1234/apply"
THANKS_URL = "https://jobs.lever.co/acme/1234/thanks"

REVIEW_FORM_WITH_FOOTER = """
<html><body>
<form id="application-form" action="/acme/1234/apply" method="post">
  <label for="name">Full name</label><input id="name" name="name" value="Asha Test">
  <button type="submit" id="btn-submit">Submit application</button>
</form>
<footer><p>Thank you for applying to Acme! We read every application.</p></footer>
</body></html>
"""

THANKS_PAGE = """
<html><body><h1>Application submitted!</h1>
<p>Thank you for applying to Acme. We will be in touch.</p></body></html>
"""


class _NoDriver:
    @property
    def name(self) -> str:
        return "none"

    async def run(self, spec: StepSpec) -> StepResult:
        msg = "tier 1 must not call a model"
        raise AssertionError(msg)


NO_DRIVER: BrainDriver = _NoDriver()


class PageSession(FakeSession):
    """A fake session showing a fixed page; ``submit_status`` is what the gate saw."""

    def __init__(
        self,
        html: str,
        *,
        url: str = APPLY_URL,
        status: ApplyStatus | None = None,
        submit: SubmitApplicationOutput | None = None,
    ) -> None:
        super().__init__("asha", "opp-1", submit=submit)
        self._page = html
        self._url = url
        self._status = status

    @property
    def submit_status(self) -> ApplyStatus | None:
        return self._status

    @property
    def dry_run_stop(self) -> str | None:
        return None

    @property
    def untraced_fields(self) -> list[str]:
        return []

    async def current_url(self) -> str:
        return self._url

    async def html(self) -> str:
        return self._page


@pytest.fixture
def job(sample_posting: JobPosting) -> ApplyJob:
    return ApplyJob(
        member_id="asha",
        opportunity_id="opp-1",
        posting=sample_posting,
        apply_url=APPLY_URL,
        portal=PortalKind.LEVER,
        allowed_hosts=allowed_hosts(APPLY_URL, PortalKind.LEVER),
        idempotency_key=IdempotencyKey.for_submit("asha", "opp-1"),
        resume=ResumeArtifact(
            path="/data/asha/resumes/opp-1/resume.pdf",
            sha256="a" * 64,
            format=OutputFormat.PDF,
            page_count=1,
        ),
    )


def _ctx(job: ApplyJob, session: FakeSession | RecordingSession) -> ApplyContext:
    return ApplyContext(
        job=job, session=session, answers=StaticAnswerProvider({}), policy=InMemoryPolicy()
    )


@pytest.mark.parametrize("gate_saw", [None, ApplyStatus.UNKNOWN])
async def test_verify_on_the_form_page_with_a_thanks_footer_is_unknown(
    job: ApplyJob, gate_saw: ApplyStatus | None
) -> None:
    """The reproduction from review: Lever's verify on the review form, Submit still
    shown, footer "Thank you for applying to Acme!" used to return ``submitted``."""
    session = PageSession(REVIEW_FORM_WITH_FOOTER, status=gate_saw)
    verified = await LeverAdapter().verify(_ctx(job, session))
    assert verified.status is ApplyStatus.UNKNOWN, verified


async def test_verify_on_the_form_page_without_gate_observation_is_unknown(
    job: ApplyJob,
) -> None:
    """A session that does not report what the gate saw still cannot count a page
    that shows the form's Submit control, footer or not."""

    class Unobserved(FakeSession):
        async def current_url(self) -> str:
            return APPLY_URL

        async def html(self) -> str:
            return REVIEW_FORM_WITH_FOOTER

    verified = await LeverAdapter().verify(_ctx(job, Unobserved("asha", "opp-1")))
    assert verified.status is ApplyStatus.UNKNOWN
    assert "Submit control" in verified.reason


async def test_verify_counts_only_what_the_gate_saw(job: ApplyJob) -> None:
    confirmed = PageSession(THANKS_PAGE, url=THANKS_URL, status=ApplyStatus.SUBMITTED)
    verified = await LeverAdapter().verify(_ctx(job, confirmed))
    assert verified.status is ApplyStatus.SUBMITTED
    # The same thanks page, but the gate never saw a new confirmation after its press.
    unseen = PageSession(THANKS_PAGE, url=THANKS_URL, status=ApplyStatus.UNKNOWN)
    assert (await LeverAdapter().verify(_ctx(job, unseen))).status is ApplyStatus.UNKNOWN
    # Wrapped in the spine's recorder, the gated session's own status still decides.
    wrapped = RecordingSession(PageSession(THANKS_PAGE, url=THANKS_URL, status=None))
    assert (await LeverAdapter().verify(_ctx(job, wrapped))).status is ApplyStatus.UNKNOWN
    wrapped_ok = RecordingSession(
        PageSession(THANKS_PAGE, url=THANKS_URL, status=ApplyStatus.SUBMITTED)
    )
    assert (await LeverAdapter().verify(_ctx(job, wrapped_ok))).status is ApplyStatus.SUBMITTED


async def test_tier1_unknown_submit_on_a_footer_page_stays_unknown(job: ApplyJob) -> None:
    """End to end through the tier-1 executor with the real Lever adapter: the gate
    answers ``unknown`` (no new confirmation within its wait) and the page still shows
    the form under a thanks footer. The outcome stays ``unknown``, so the workflow parks
    the job for a re-check instead of recording ``submitted`` (BF2, R1)."""
    gate_unknown = SubmitApplicationOutput(
        status=SubmitStatus.UNKNOWN, detail="no confirmation appeared"
    )
    session = PageSession(REVIEW_FORM_WITH_FOOTER, status=ApplyStatus.UNKNOWN, submit=gate_unknown)
    executor = AdapterApplyExecutor(
        [LeverAdapter()],
        FakeSessions(lambda _job: session),
        lambda member: StaticAnswerProvider({"full_name": "Asha Test"}),
        InMemoryPolicy(),
    )
    outcome = await executor.apply(job, driver=NO_DRIVER)
    assert outcome.status is ApplyStatus.UNKNOWN, outcome
    assert outcome.adapter == "lever"
    assert [a for a in session.actions if a.startswith("submit:")] == ["submit:css=#btn-submit"]


async def test_tier1_adapter_verify_cannot_upgrade_an_unknown_submit(job: ApplyJob) -> None:
    """Whatever an adapter's own ``verify`` claims, an ``unknown`` submit stays unknown;
    the executor does not consult it."""
    adapter = FakeAdapter(
        submit=ApplyOutcome(status=ApplyStatus.UNKNOWN),
        verify=ApplyOutcome(status=ApplyStatus.SUBMITTED, confirmation_text="Thanks for applying"),
    )
    testbed_job = job.model_copy(update={"apply_url": "http://127.0.0.1:8000/jobs/backend-1"})
    executor = AdapterApplyExecutor(
        [adapter], FakeSessions(), lambda member: StaticAnswerProvider({}), InMemoryPolicy()
    )
    outcome = await executor.apply(testbed_job, driver=NO_DRIVER)
    assert outcome.status is ApplyStatus.UNKNOWN
    assert adapter.calls == ["fill", "submit"]
