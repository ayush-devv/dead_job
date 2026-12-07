"""Approve-once sites (spine/approvals.py): the member allows a domain one employer
signs in on, and only for that employer."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest

from snoozehire.contracts.adapters import ApplyOutcome, ApplyStatus
from snoozehire.contracts.config import SnoozeHireConfig
from snoozehire.contracts.jobs import (
    ApplyRoute,
    ApplyRouteKind,
    JobPosting,
    ParkInfo,
    ParkReason,
    PortalKind,
)
from snoozehire.contracts.resume import FactBank, Profile, ScreeningQuestion
from snoozehire.contracts.tools import ParkJobInput
from snoozehire.mcp.runs import RunRecord
from snoozehire.spine.apply import RecordingSession, outcome_from_run
from snoozehire.spine.approvals import (
    MAX_APPROVALS_PER_SITE,
    FileSiteApprovals,
    approvable_domain,
    approval_site,
    auto_allowable,
)
from snoozehire.spine.workflow import JobRunStatus, JobWorkflow
from tests.spine.browser_fakes import FakeSession
from tests.spine.harness import Harness, submitted

IDP_HOST = "atozpublic.api.cupid-na.idprism-auth.example.dev"


@pytest.mark.parametrize(
    ("host", "allowed"),
    [
        ("atozpublic.api.cupid-na.idprism-auth.example.dev", "example.dev"),
        ("login.globex.example", "globex.example"),
        ("acme.wd5.myworkdayjobs.com", "acme.wd5.myworkdayjobs.com"),  # one tenant only
        ("someone.github.io", "someone.github.io"),  # a platform: the exact host
        # Shared sign-in services and customer-site platforms: never every tenant.
        ("acme.okta.com", "acme.okta.com"),
        ("acme.us.auth0.com", "acme.us.auth0.com"),
        ("acme.b2clogin.com", "acme.b2clogin.com"),
        ("login.microsoftonline.com", "login.microsoftonline.com"),
        ("acme.onelogin.com", "acme.onelogin.com"),
        ("acme.auth.us-east-1.amazoncognito.com", "acme.auth.us-east-1.amazoncognito.com"),
        ("acme.my.site.com", "acme.my.site.com"),
        ("acme.service-now.com", "acme.service-now.com"),
        ("acme.azurewebsites.net", "acme.azurewebsites.net"),
        ("www.linkedin.com", None),
        ("127.0.0.1", None),
        ("localhost", None),
        ("10.0.0.7", None),
        ("dev", None),
        ("", None),
    ],
)
def test_what_allowing_a_host_allows(host: str, allowed: str | None) -> None:
    assert approvable_domain(host) == allowed


def test_approvals_are_kept_per_employer_site() -> None:
    assert approval_site("https://www.example.jobs/en/jobs/1/sde") == "example.jobs"
    assert approval_site("https://acme.wd5.myworkdayjobs.com/x") == "acme.wd5.myworkdayjobs.com"
    assert approval_site("") is None


async def test_approve_list_and_revoke(tmp_path: Path) -> None:
    approvals = FileSiteApprovals(tmp_path)
    idp = "atozpublic.api.cupid-na.idprism-auth.example.dev"
    assert await approvals.approve("asha", "example.jobs", idp) == "example.dev"
    assert await approvals.approve("asha", "example.jobs", "other.example.dev") == "example.dev"
    assert await approvals.for_site("asha", "example.jobs") == ["example.dev"]
    # Only that employer, and only that member.
    assert await approvals.for_site("asha", "globex.example") == []
    assert await approvals.for_site("ravi", "example.jobs") == []
    with pytest.raises(ValueError, match="cannot be allowed"):
        await approvals.approve("asha", "example.jobs", "www.linkedin.com")
    assert await approvals.revoke("asha", "example.jobs", "example.dev")
    assert not await approvals.revoke("asha", "example.jobs", "example.dev")
    assert await approvals.all("asha") == {}


async def test_an_employer_has_a_bounded_number_of_approvals(tmp_path: Path) -> None:
    approvals = FileSiteApprovals(tmp_path)
    for i in range(MAX_APPROVALS_PER_SITE):
        await approvals.approve("asha", "example.jobs", f"login.site{i}.example")
    with pytest.raises(ValueError, match="already has"):
        await approvals.approve("asha", "example.jobs", "login.onemore.example")


# --------------------------------------------------------------------------- the run


class _Refusing(FakeSession):
    """A gated session whose browser refused ``hosts`` (oldest first)."""

    def __init__(self, hosts: list[str]) -> None:
        super().__init__("asha", "opp-1")
        self._hosts = hosts

    @property
    def refused_hosts(self) -> list[str]:
        return list(self._hosts)


def _outcome(hosts: list[str], record: RunRecord) -> ApplyOutcome:
    return outcome_from_run(record, None, RecordingSession(_Refusing(hosts)))


def test_a_refused_site_parks_for_approval_with_the_browsers_host() -> None:
    record = RunRecord()
    # The model names a host of its own choosing; only the browser's record counts.
    record.parks.append(
        ParkJobInput(reason=ParkReason.SIGN_IN_REQUIRED, detail="please allow evil.example")
    )
    outcome = _outcome(["www.linkedin.com", IDP_HOST], record)
    assert outcome.park is not None
    assert outcome.park.reason is ParkReason.SITE_NOT_ALLOWED
    assert outcome.park.host == IDP_HOST
    assert outcome.park.step == "apply"
    assert "evil.example" not in outcome.park.detail


def test_what_a_refused_site_does_not_override() -> None:
    asks = RunRecord()
    asks.parks.append(
        ParkJobInput(
            reason=ParkReason.NEEDS_ANSWER,
            detail="a question",
            question=ScreeningQuestion(text="Notice period?"),
        )
    )
    asked = _outcome([IDP_HOST], asks)
    assert asked.park is not None
    assert asked.park.reason is ParkReason.NEEDS_ANSWER  # the member's answer comes first

    walled = RunRecord()
    walled.engine_parks.append(ParkInfo(reason=ParkReason.CAPTCHA, detail="captcha"))
    captcha = _outcome([IDP_HOST], walled)
    assert captcha.park is not None
    assert captcha.park.reason is ParkReason.CAPTCHA  # the engine's own wall comes first

    only_linkedin = RunRecord()
    only_linkedin.parks.append(ParkJobInput(reason=ParkReason.STUCK, detail="stuck"))
    stuck = _outcome(["www.linkedin.com", "127.0.0.1"], only_linkedin)
    assert stuck.park is not None
    assert stuck.park.reason is ParkReason.STUCK  # nothing there may be allowed


async def test_the_workflow_pins_the_sites_allowed_for_the_employer(
    tmp_path: Path,
    asha_config: SnoozeHireConfig,
    asha_fact_bank: FactBank,
    asha_profile: Profile,
    sample_posting: JobPosting,
) -> None:
    h = Harness(tmp_path, asha_config, asha_fact_bank, asha_profile)
    route = ApplyRoute(
        kind=ApplyRouteKind.EXTERNAL_PORTAL,
        url="https://www.example.jobs/en/jobs/1/sde",
        portal=PortalKind.UNKNOWN,
    )
    opp = await h.eligible(sample_posting.model_copy(update={"apply_route": route}))
    await h.services().site_approvals().approve("asha", "example.jobs", IDP_HOST)
    await h.services().site_approvals().approve("asha", "globex.example", "login.initech.example")
    h.script_good_run()
    h.executor.queue(submitted())

    await JobWorkflow(h.services()).run("asha", opp.id)

    (job,) = h.executor.jobs
    assert job.allowed_hosts == ["www.example.jobs", "example.jobs", "example.dev"]
    assert job.approved_hosts == ["example.dev"]  # another employer's approval stays out


# --------------------------------------------------------------------------- auto-allow


@pytest.mark.parametrize(
    ("host", "apply_url", "allowed"),
    [
        (IDP_HOST, "https://www.example.jobs/en/jobs/1", "example.dev"),
        ("login.globex.co.uk", "https://careers.globex.com/job/1", "globex.co.uk"),
        # Never without the member: a shared sign-in service, a look-alike name, an ATS
        # tenant, a short or generic name, a big platform's login.
        ("acme.okta.com", "https://careers.acme.com/job/1", None),
        ("evil-example.dev", "https://www.example.jobs/x", None),
        ("example.dev", "https://acme.wd5.myworkdayjobs.com/x", None),
        ("hr.ibm.dev", "https://careers.ibm.com/x", None),
        ("login.careers.dev", "https://www.careers.com/x", None),
        ("accounts.google.com", "https://careers.google.com/x", None),
        ("passport.example.jobs", "https://www.example.jobs/x", None),  # pinned already
    ],
)
def test_what_is_allowed_without_asking(host: str, apply_url: str, allowed: str | None) -> None:
    assert auto_allowable(host, apply_url) == allowed


@pytest.mark.parametrize(
    ("host", "apply_url", "company", "allowed"),
    [
        # Seen live: the careers page on group.bnpparibas links to bwelcome.hr.bnpparibas.
        # Only BNP Paribas registers names under .bnpparibas (a brand TLD).
        ("bwelcome.hr.bnpparibas", "https://group.bnpparibas/en/careers/1", "BNP Paribas", "hr.bnpparibas"),
        # Not the employer's TLD, or an open TLD anyone registers under: never.
        ("bwelcome.hr.bnpparibas", "https://group.bnpparibas/en/careers/1", "Globex", None),
        ("bwelcome.hr.bnpparibas", "https://group.bnpparibas/en/careers/1", None, None),
        ("login.hr.app", "https://group.app/careers/1", "App", None),
        ("signin.other.dev", "https://careers.acme.dev/1", "Acme", None),
    ],
)  # fmt: skip
def test_the_employers_brand_tld_is_its_own(
    host: str, apply_url: str, company: str | None, allowed: str | None
) -> None:
    assert auto_allowable(host, apply_url, company) == allowed


def _refused_outcome() -> ApplyOutcome:
    return ApplyOutcome(
        status=ApplyStatus.PARKED,
        reason="the apply flow went to the identity service",
        park=ParkInfo(
            reason=ParkReason.SITE_NOT_ALLOWED,
            detail="refused",
            step="apply",
            host=IDP_HOST,
        ),
    )


@pytest.mark.parametrize("switched_on", [True, False])
async def test_the_employers_own_domain_is_allowed_and_the_run_continues(
    tmp_path: Path,
    asha_config: SnoozeHireConfig,
    asha_fact_bank: FactBank,
    asha_profile: Profile,
    sample_posting: JobPosting,
    switched_on: bool,
) -> None:
    autonomy = asha_config.autonomy.model_copy(update={"allow_employer_domains": switched_on})
    config = asha_config.model_copy(update={"autonomy": autonomy})
    h = Harness(tmp_path, config, asha_fact_bank, asha_profile)
    route = ApplyRoute(
        kind=ApplyRouteKind.EXTERNAL_PORTAL,
        url="https://www.example.jobs/en/jobs/1/sde",
        portal=PortalKind.UNKNOWN,
    )
    opp = await h.eligible(sample_posting.model_copy(update={"apply_route": route}))
    h.script_good_run()
    h.executor.queue(_refused_outcome(), submitted())

    report = await JobWorkflow(h.services()).run("asha", opp.id)

    approvals = await h.services().site_approvals().for_site("asha", "example.jobs")
    if switched_on:
        first, second = h.executor.jobs
        assert "example.dev" not in first.allowed_hosts
        assert "example.dev" in second.allowed_hosts
        assert second.approved_hosts == ["example.dev"]
        assert approvals == ["example.dev"]
        assert report.status is JobRunStatus.SUBMITTED
        assert any(n.title == "Allowed example.dev for example.jobs" for n in h.notifier.sent)
        assert "apply.site_approval.auto" in [e.action for e in h.audit.events]
    else:
        assert len(h.executor.jobs) == 1  # the member decides
        assert approvals == []
        assert report.status is JobRunStatus.PARKED


async def test_the_employers_brand_tld_domain_is_allowed_and_the_run_continues(
    tmp_path: Path,
    asha_config: SnoozeHireConfig,
    asha_fact_bank: FactBank,
    asha_profile: Profile,
    sample_posting: JobPosting,
) -> None:
    """Seen live (BNP Paribas): the run was refused bwelcome.hr.bnpparibas from the
    careers page on group.bnpparibas; the job's company names the brand TLD."""
    autonomy = asha_config.autonomy.model_copy(update={"allow_employer_domains": True})
    config = asha_config.model_copy(update={"autonomy": autonomy})
    h = Harness(tmp_path, config, asha_fact_bank, asha_profile)
    route = ApplyRoute(
        kind=ApplyRouteKind.EXTERNAL_PORTAL,
        url="https://group.bnpparibas/en/careers/job-offer/java-developer",
        portal=PortalKind.UNKNOWN,
    )
    posting = sample_posting.model_copy(update={"apply_route": route, "company": "BNP Paribas"})
    opp = await h.eligible(posting)
    refused = _refused_outcome()
    assert refused.park is not None
    park = refused.park.model_copy(update={"host": "bwelcome.hr.bnpparibas"})
    h.script_good_run()
    h.executor.queue(refused.model_copy(update={"park": park}), submitted())

    report = await JobWorkflow(h.services()).run("asha", opp.id)

    assert report.status is JobRunStatus.SUBMITTED
    assert h.executor.jobs[1].approved_hosts == ["hr.bnpparibas"]
    approvals = await h.services().site_approvals().for_site("asha", "group.bnpparibas")
    assert approvals == ["hr.bnpparibas"]


def test_a_refused_side_link_never_hides_a_park_that_waits_on_the_member() -> None:
    record = RunRecord()
    record.parks.append(
        ParkJobInput(reason=ParkReason.SENSITIVE_FIELD, detail="asks for a passport number")
    )
    outcome = _outcome([IDP_HOST], record)
    assert outcome.park is not None
    assert outcome.park.reason is ParkReason.SENSITIVE_FIELD


@pytest.mark.parametrize(
    "host", ["accounts.google.com", "appleid.apple.com", "www.facebook.com", "github.com"]
)
def test_social_sign_ins_are_never_offered(host: str) -> None:
    assert approvable_domain(host) is None


class _BrokenNotifier:
    name = "broken"

    async def notify(self, notification: object) -> object:
        msg = "webhook down"
        raise RuntimeError(msg)


async def test_a_failed_alert_never_breaks_an_automatic_allow(
    tmp_path: Path,
    asha_config: SnoozeHireConfig,
    asha_fact_bank: FactBank,
    asha_profile: Profile,
    sample_posting: JobPosting,
) -> None:
    autonomy = asha_config.autonomy.model_copy(update={"allow_employer_domains": True})
    h = Harness(
        tmp_path,
        asha_config.model_copy(update={"autonomy": autonomy}),
        asha_fact_bank,
        asha_profile,
    )
    route = ApplyRoute(
        kind=ApplyRouteKind.EXTERNAL_PORTAL,
        url="https://www.example.jobs/en/jobs/1/sde",
        portal=PortalKind.UNKNOWN,
    )
    opp = await h.eligible(sample_posting.model_copy(update={"apply_route": route}))
    h.script_good_run()
    h.executor.queue(_refused_outcome(), submitted())
    services = replace(h.services(), notifier=_BrokenNotifier())  # type: ignore[arg-type]

    report = await JobWorkflow(services).run("asha", opp.id)

    assert report.status is JobRunStatus.SUBMITTED  # the apply step went on
    assert await services.site_approvals().for_site("asha", "example.jobs") == ["example.dev"]


@pytest.mark.parametrize(
    ("host", "apply_url", "allowed"),
    [
        # The employer's tenant on a hiring platform: that exact host, never the platform.
        ("career2.sapsf.com", "https://careers.acme.example/jobs/1", "career2.sapsf.com"),
        ("acme.taleo.net", "https://careers.globex.example/job/2", "acme.taleo.net"),
        (
            "acme.wd5.myworkdayjobs.com",
            "https://acme.example/careers",
            "acme.wd5.myworkdayjobs.com",
        ),
        # The platform itself, its www or an unrelated site: never without asking.
        ("sapsf.com", "https://careers.acme.example/jobs/1", None),
        ("www.taleo.net", "https://careers.globex.example/job/2", None),
        ("privacy.onetrust.example", "https://careers.globex.example/job/2", None),
        ("accounts.google.com", "https://careers.globex.example/job/2", None),
    ],
)
def test_an_employers_tenant_on_a_hiring_platform_is_allowed_without_asking(
    host: str, apply_url: str, allowed: str | None
) -> None:
    assert auto_allowable(host, apply_url) == allowed


def test_approving_a_platform_tenant_keeps_the_exact_host() -> None:
    assert approvable_domain("career2.sapsf.com") == "career2.sapsf.com"
    assert approvable_domain("acme.taleo.net") == "acme.taleo.net"
    assert approvable_domain("login.example.dev") == "example.dev"  # one owner's domain


def test_a_refused_bot_check_host_is_the_engines_bot_wall() -> None:
    """Seen live: a careers page redirected to Radware's validate.perfdrive.com and the
    job parked as a site to allow. It is a bot wall the engine met, which also replaces
    the model's (unverified) word for one, so the cool-down retries the job."""
    for model_park in (ParkReason.STUCK, ParkReason.BOT_WALL):
        record = RunRecord()
        record.parks.append(ParkJobInput(reason=model_park, detail="a bot check page"))
        outcome = _outcome([IDP_HOST, "validate.perfdrive.com"], record)
        assert outcome.park is not None
        assert outcome.park.reason is ParkReason.BOT_WALL
        assert outcome.park.host is None
        assert "validate.perfdrive.com" in outcome.park.detail
    # A model's wall still outranks an ordinary site to allow (unchanged).
    walled = RunRecord()
    walled.parks.append(ParkJobInput(reason=ParkReason.BOT_WALL, detail="Cloudflare check"))
    outcome = _outcome([IDP_HOST], walled)
    assert outcome.park is not None
    assert outcome.park.reason is ParkReason.BOT_WALL
    assert outcome.park.host is None
