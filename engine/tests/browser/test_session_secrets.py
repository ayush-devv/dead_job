"""``fill_credential``, ``fill_otp`` and masked evidence (SEC1, B4, B5, BF3, BF4)."""

from __future__ import annotations

import gzip
from pathlib import Path

import pytest
from pydantic import SecretStr

from snoozehire.browser.services import VaultAccountService
from snoozehire.contracts.connectors import PortalAccount, SecretRef
from snoozehire.contracts.policy import BudgetKind, PolicyRefusal
from snoozehire.contracts.tools import (
    CredentialField,
    EvidenceKind,
    FillCredentialInput,
    FillOtpInput,
    FillOtpStatus,
    OtpKind,
)
from tests.browser.conftest import Harness
from tests.browser.helpers import MEMBER, OTP_CODE, PASSWORD, FakeMail, StaticAccounts

pytestmark = pytest.mark.slow


def _stored_text(path: str) -> str:
    raw = Path(path).read_bytes()
    return gzip.decompress(raw).decode() if path.endswith(".gz") else raw.decode()


async def _with_account(harness: Harness) -> StaticAccounts:
    ref = SecretRef(member_id=MEMBER, name="portal/127.0.0.1/password")
    await harness.secrets.put(ref, SecretStr(PASSWORD))
    account = PortalAccount(
        member_id=MEMBER, host="127.0.0.1", email="asha.test@example.com", password_ref=ref
    )
    harness.policy.autonomy = harness.policy.autonomy.model_copy(update={"portal_sign_in": True})
    return StaticAccounts([account])


async def test_fill_credential_types_but_never_returns(harness: Harness) -> None:
    deps = harness.deps(accounts=await _with_account(harness))
    session = await harness.open("pages/otp.html", deps=deps)
    out = await session.fill_credential(
        FillCredentialInput(target="css=#password", field=CredentialField.PASSWORD)
    )
    assert out.ok
    assert PASSWORD not in out.model_dump_json()
    assert await session.page.input_value("#password") == PASSWORD
    out = await session.fill_credential(
        FillCredentialInput(target="css=#username", field=CredentialField.EMAIL)
    )
    assert out.ok
    assert await session.page.input_value("#username") == "asha.test@example.com"
    # The password never lands in the trace or the stored evidence.
    trace = await session.save_evidence(EvidenceKind.STEP_TRACE, "trace")
    page = await session.save_evidence(EvidenceKind.PAGE_HTML, "page")
    await session.page.eval_on_selector(
        "#password", "(e, v) => e.setAttribute('value', v)", PASSWORD
    )
    page2 = await session.save_evidence(EvidenceKind.PAGE_HTML, "page-with-attr")
    for ref in (trace, page, page2):
        assert PASSWORD not in _stored_text(ref.path)
    assert all(PASSWORD not in repr(e) for e in session.trace)


async def test_fill_credential_refuses_mismatched_fields(harness: Harness) -> None:
    deps = harness.deps(accounts=await _with_account(harness))
    session = await harness.open("pages/otp.html", deps=deps)
    out = await session.fill_credential(
        FillCredentialInput(target="css=#username", field=CredentialField.PASSWORD)
    )
    assert not out.ok
    assert await session.page.input_value("#username") == ""


async def test_fill_credential_needs_autonomy_and_an_account(harness: Harness) -> None:
    session = await harness.open("pages/otp.html")
    out = await session.fill_credential(
        FillCredentialInput(target="css=#password", field=CredentialField.PASSWORD)
    )
    assert not out.ok
    assert "no portal account" in out.detail
    accounts = await _with_account(harness)
    harness.policy.autonomy = harness.policy.autonomy.model_copy(update={"portal_sign_in": False})
    deps = harness.deps(accounts=accounts)
    session = await harness.open("pages/otp.html", deps=deps, opportunity_id="opp-2")
    out = await session.fill_credential(
        FillCredentialInput(target="css=#password", field=CredentialField.PASSWORD)
    )
    assert out.detail == PolicyRefusal.AUTONOMY_OFF.value
    assert await session.page.input_value("#password") == ""


async def test_fill_otp_types_the_code_without_returning_it(harness: Harness) -> None:
    session = await harness.open("pages/otp.html")
    out = await session.fill_otp(FillOtpInput(target="css=#code"))
    assert out.status is FillOtpStatus.FILLED
    assert out.reads_used == 1
    assert OTP_CODE not in out.model_dump_json()
    assert await session.page.input_value("#code") == OTP_CODE
    request = harness.mail.requests[0]
    assert request.member_id == MEMBER
    assert request.max_reads == 2
    assert request.sender_domains
    assert "127.0.0.1" not in request.sender_domains
    shot = await session.save_evidence(EvidenceKind.PAGE_HTML, "after-otp")
    assert OTP_CODE not in _stored_text(shot.path)
    assert all(OTP_CODE not in repr(e) for e in session.trace)


async def test_otp_reads_are_capped_per_form(harness: Harness) -> None:
    deps = harness.deps(mail=FakeMail(code=None))
    session = await harness.open("pages/otp.html", deps=deps)
    first = await session.fill_otp(FillOtpInput(target="css=#code"))
    assert first.status is FillOtpStatus.NOT_FOUND
    assert first.reads_used == 2
    third = await session.fill_otp(FillOtpInput(target="css=#code"))
    assert third.status is FillOtpStatus.REFUSED


async def test_otp_policy_budget_and_autonomy(harness: Harness) -> None:
    harness.limit(BudgetKind.OTP_READS_PER_FORM, 0)
    session = await harness.open("pages/otp.html")
    out = await session.fill_otp(FillOtpInput(target="css=#code"))
    assert out.status is FillOtpStatus.REFUSED
    assert out.detail == PolicyRefusal.CAP_REACHED.value
    assert harness.mail.requests == []


async def test_otp_link_must_be_pinned(harness: Harness) -> None:
    evil = harness.site.url("pages/evil.html", host="localhost")
    deps = harness.deps(mail=FakeMail(code=None, link=evil))
    session = await harness.open("pages/otp.html", deps=deps)
    out = await session.fill_otp(FillOtpInput(kind=OtpKind.LINK))
    assert out.status is FillOtpStatus.REFUSED
    assert evil not in out.model_dump_json()
    good = harness.site.url("pages/thanks.html")
    deps = harness.deps(mail=FakeMail(code=None, link=good))
    session = await harness.open("pages/otp.html", deps=deps, opportunity_id="opp-2")
    out = await session.fill_otp(FillOtpInput(kind=OtpKind.LINK))
    assert out.status is FillOtpStatus.LINK_OPENED
    assert good not in out.model_dump_json()


async def test_no_mailbox_refuses(harness: Harness) -> None:
    deps = harness.deps(mail=None)
    session = await harness.open("pages/otp.html", deps=deps)
    out = await session.fill_otp(FillOtpInput(target="css=#code"))
    assert out.status is FillOtpStatus.REFUSED


async def test_a_sign_in_on_an_allowed_site_uses_the_employers_account(harness: Harness) -> None:
    """Approve once (ADR-0005): the employer (here ``localhost``) signs in on a site the
    member allowed for it (here ``127.0.0.1``); one account, kept under the employer's
    own site, serves both. Without the approval the other site has no account."""
    ref = SecretRef(member_id=MEMBER, name="portal/localhost/password")
    await harness.secrets.put(ref, SecretStr(PASSWORD))
    account = PortalAccount(
        member_id=MEMBER, host="localhost", email="asha.test@example.com", password_ref=ref
    )
    harness.policy.autonomy = harness.policy.autonomy.model_copy(update={"portal_sign_in": True})
    sign_in = harness.site.url("pages/otp.html", host="127.0.0.1")
    for opportunity_id, approved in (("opp-1", ["127.0.0.1"]), ("opp-2", [])):
        session = await harness.open(
            "pages/otp.html",
            host="localhost",
            deps=harness.deps(accounts=StaticAccounts([account])),
            opportunity_id=opportunity_id,
            allowed_hosts=["localhost", "127.0.0.1"],
            approved_hosts=approved,
        )
        await session.goto(sign_in)
        out = await session.fill_credential(
            FillCredentialInput(target="css=#password", field=CredentialField.PASSWORD)
        )
        typed = await session.page.input_value("#password")
        if approved:
            assert out.ok
            assert typed == PASSWORD
        else:
            assert not out.ok
            assert "no portal account" in out.detail
            assert typed == ""


class _ConfirmingAccounts(StaticAccounts):
    """Accounts that record which ones the session confirmed (B3)."""

    def __init__(self, accounts: list[PortalAccount]) -> None:
        super().__init__(accounts)
        self.confirmed: list[str] = []

    async def confirm(self, member_id: str, host: str) -> bool:
        self.confirmed.append(host)
        return True


async def test_a_new_account_is_created_first_and_confirmed_by_the_sites_code(
    harness: Harness,
) -> None:
    """B3: the run is told an engine-made account is new (use the create-account form);
    the code the site mails to the member confirms it."""
    ref = SecretRef(member_id=MEMBER, name="portal/127.0.0.1/password")
    await harness.secrets.put(ref, SecretStr(PASSWORD))
    account = PortalAccount(
        member_id=MEMBER,
        host="127.0.0.1",
        email="asha.test@example.com",
        password_ref=ref,
        created_by_engine=True,
        confirmed=False,
    )
    harness.policy.autonomy = harness.policy.autonomy.model_copy(update={"portal_sign_in": True})
    accounts = _ConfirmingAccounts([account])
    session = await harness.open("pages/otp.html", deps=harness.deps(accounts=accounts))
    out = await session.fill_credential(
        FillCredentialInput(target="css=#password", field=CredentialField.PASSWORD)
    )
    assert out.ok
    assert "create-account form" in out.detail
    assert accounts.confirmed == []  # typing it proves nothing yet
    otp = await session.fill_otp(FillOtpInput(target="css=#code"))
    assert otp.status is FillOtpStatus.FILLED
    assert accounts.confirmed == ["127.0.0.1"]


async def test_every_step_of_an_allowed_sign_in_uses_one_account(harness: Harness) -> None:
    """The e-mail typed on the employer's own sign-in subdomain and the password on the
    site the member allowed are one account, kept under the employer's site; without an
    approval each host keeps its own (as before)."""
    approved = await harness.open(
        "pages/otp.html",
        host="www.example.jobs",
        goto=False,
        allowed_hosts=["www.example.jobs", "example.jobs", "example.dev"],
        approved_hosts=["example.dev"],
    )
    account_host = approved._account_host  # pyright: ignore[reportPrivateUsage]
    assert account_host("passport.example.jobs") == "example.jobs"
    assert account_host("atozpublic.api.cupid-na.idprism-auth.example.dev") == "example.jobs"
    assert account_host("login.globex.example") == "login.globex.example"
    plain = await harness.open(
        "pages/otp.html",
        host="www.example.jobs",
        goto=False,
        opportunity_id="opp-2",
        allowed_hosts=["www.example.jobs", "example.jobs"],
    )
    plain_host = plain._account_host  # pyright: ignore[reportPrivateUsage]
    # The employer's own sign-in subdomain uses the employer account even before any
    # approval, so the first run and the later ones share one account.
    assert plain_host("passport.example.jobs") == "example.jobs"
    assert plain_host("www.example.jobs") == "www.example.jobs"  # the apply host itself
    tenant = await harness.open(
        "pages/otp.html",
        host="acme.wd5.myworkdayjobs.com",
        goto=False,
        opportunity_id="opp-3",
        allowed_hosts=["acme.wd5.myworkdayjobs.com"],
    )
    tenant_host = tenant._account_host  # pyright: ignore[reportPrivateUsage]
    assert tenant_host("acme.wd5.myworkdayjobs.com") == "acme.wd5.myworkdayjobs.com"


async def test_an_email_field_alone_never_makes_an_account(harness: Harness) -> None:
    """B3, seen live on a guest form: typing the e-mail made an unconfirmed "account".
    Only a password field makes one; the e-mail is typed from the sign-up address."""
    harness.policy.autonomy = harness.policy.autonomy.model_copy(
        update={"portal_sign_in": True, "account_creation": True}
    )
    accounts = VaultAccountService(
        harness.secrets, harness.policy, email="asha.test@example.com", auto_create=True
    )
    session = await harness.open("pages/otp.html", deps=harness.deps(accounts=accounts))
    email = await session.fill_credential(
        FillCredentialInput(target="css=#username", field=CredentialField.EMAIL)
    )
    assert email.ok, email.detail
    assert await session.page.input_value("#username") == "asha.test@example.com"
    assert await accounts.find(MEMBER, "127.0.0.1") is None  # no account made
    password = await session.fill_credential(
        FillCredentialInput(target="css=#password", field=CredentialField.PASSWORD)
    )
    assert password.ok, password.detail
    made = await accounts.find(MEMBER, "127.0.0.1")
    assert made is not None  # the password field made it
    assert str(made.email) == "asha.test@example.com"


async def test_the_live_view_gets_action_names_and_hosts_never_values(harness: Harness) -> None:
    """The console's live view (in memory): what the session did, on which host. The
    password and the code it typed never reach it."""
    seen: list[tuple[str, str, str]] = []

    def live(name: str, status: str, host: str = "") -> None:
        seen.append((name, status, host))

    deps = harness.deps(accounts=await _with_account(harness), live=live)
    session = await harness.open("pages/otp.html", deps=deps)
    await session.fill_credential(
        FillCredentialInput(target="css=#password", field=CredentialField.PASSWORD)
    )
    await session.fill_otp(FillOtpInput(target="css=#code"))
    names = [name for name, _, _ in seen]
    assert {"goto", "fill_credential", "fill_otp"} <= set(names)
    assert {host for _, _, host in seen} == {"127.0.0.1"}
    flat = " ".join(" ".join(entry) for entry in seen)
    assert PASSWORD not in flat
    assert OTP_CODE not in flat
