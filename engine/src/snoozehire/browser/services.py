"""Services the gated session depends on, as small protocols plus default implementations.

* :class:`AtsGate`: has the ATS loop finished for this job (C5-C7, C10)? Checked by
  ``submit_application`` (ADR-0005).
* :class:`ApplyEvents`: lifecycle side of a submit, an unplanned submit or a park (E2,
  BF2). :class:`StoreApplyEvents` writes them to the opportunity store.
* :class:`AccountLookup`: host -> portal account (BF4, B3, B5). :class:`VaultAccountService`
  keeps accounts in memory with passwords in the vault and can create one (opt-in, B3).
* :class:`ObservedSession`: what a gated session saw itself (a submit, where a dry run
  stopped, refused untraced answers); apply executors read it as engine truth (BF2, H4).
"""

from __future__ import annotations

import contextlib
import secrets as _secrets
import string
from collections.abc import Awaitable, Callable
from typing import Protocol, runtime_checkable

from pydantic import SecretStr

from snoozehire.contracts.adapters import ApplyJob, ApplyStatus
from snoozehire.contracts.connectors import PortalAccount, SecretRef, SecretStore
from snoozehire.contracts.errors import SnoozeHireError
from snoozehire.contracts.jobs import (
    POST_SUBMIT_STATES,
    LifecycleState,
    OpportunityStore,
    ParkInfo,
    ParkReason,
    can_transition,
)
from snoozehire.contracts.policy import (
    AutonomyAction,
    BudgetCharge,
    BudgetKind,
    IdempotencyKey,
    ModuleName,
    PolicyService,
    SideEffectKind,
    SideEffectOutcome,
    SideEffectRequest,
)
from snoozehire.contracts.tools import (
    ObserveScreenshotInput,
    ObserveScreenshotOutput,
    SubmitApplicationInput,
    SubmitApplicationOutput,
    SubmitStatus,
)
from snoozehire.engine_version import current_engine_version

from .hosts import host_matches

_MAX_RECREATIONS = 5
"""How often one host's engine-made account may be made again after removals."""

PASSWORD_LENGTH = 16
"""Generated portal passwords fit the common rules: 8 to 18 characters (seen live:
SuccessFactors refuses more than 18), upper and lower case, a digit and a symbol."""


def new_portal_password() -> str:
    """A new random portal password of :data:`PASSWORD_LENGTH` characters: letters and
    digits with at least one of each kind, and one ``!`` (the symbol sites accept most)."""
    rng = _secrets.SystemRandom()
    alphabet = string.ascii_letters + string.digits
    chars = [
        rng.choice(string.ascii_uppercase),
        rng.choice(string.ascii_lowercase),
        rng.choice(string.digits),
        "!",
        *(rng.choice(alphabet) for _ in range(PASSWORD_LENGTH - 4)),
    ]
    rng.shuffle(chars)
    return "".join(chars)


__all__ = [
    "HELD_PREFIX",
    "PASSWORD_LENGTH",
    "AccountLookup",
    "ApplyEvents",
    "AtsGate",
    "BlankPages",
    "ConfirmsAccounts",
    "FindsAccounts",
    "HoldsSubmit",
    "KnowsSignUpEmail",
    "ObservedSession",
    "ProvenanceAtsGate",
    "RefusedNavigations",
    "RefusedUrls",
    "StoreApplyEvents",
    "VaultAccountService",
    "VisibleRetry",
    "is_held",
    "new_portal_password",
]


@runtime_checkable
class ObservedSession(Protocol):
    """Facts a gated session observed itself, whatever its callers saw (ADR-0001 rule 1).

    A tool error or a lost ``act`` output can hide a backstop hit from a run's record;
    these properties cannot be lost that way."""

    @property
    def submit_status(self) -> ApplyStatus | None:
        """``submitted``, ``submitted_unplanned`` or ``unknown`` once Submit happened."""
        ...

    @property
    def dry_run_stop(self) -> str | None:
        """The page where a dry run stopped because a step would have been sent (H4)."""
        ...

    @property
    def untraced_fields(self) -> list[str]:
        """Labels of fields whose value was refused as untraced (QA1, BF11)."""
        ...


HELD_PREFIX = "held:"
"""How the ``unknown`` result of a held Submit (:class:`HoldsSubmit`) starts its detail."""


def is_held(output: SubmitApplicationOutput) -> bool:
    """True when ``output`` is a pressed Submit whose outcome is held for settling."""
    return output.status is SubmitStatus.UNKNOWN and output.detail.startswith(HELD_PREFIX)


@runtime_checkable
class HoldsSubmit(Protocol):
    """A gated session that can press Submit and record its outcome later, for a site
    that asks its questions only after the press (Naukri). See
    ``GatedSession.begin_submit`` and ``GatedSession.settle_submit``."""

    async def begin_submit(self, request: SubmitApplicationInput) -> SubmitApplicationOutput:
        """Press Submit through every gate check; the outcome may be held open."""
        ...

    async def settle_submit(self, *, press: str | None = None) -> SubmitApplicationOutput:
        """Record the held Submit once: ``submitted`` or ``unknown``. ``press``: the
        site's Submit control, pressed once more as part of the same held Submit (a site
        that asks for an emailed code after the first press, then needs Submit again)."""
        ...


@runtime_checkable
class RefusedNavigations(Protocol):
    """The hosts a gated session refused to open (top-level navigations and redirects
    off the job's pinned hosts), oldest first: the browser's own record (ADR-0005)."""

    @property
    def refused_hosts(self) -> list[str]:
        """Each refused host once, oldest first."""
        ...


@runtime_checkable
class RefusedUrls(Protocol):
    """The top-level URLs a gated session refused to open (navigations and popups off
    the job's pinned hosts), oldest first. Page-chosen, so untrusted: a caller may only
    move the job there with that site's own pinning (Naukri's "Apply on company site")."""

    @property
    def refused_urls(self) -> list[str]:
        """Each refused URL once, oldest first."""
        ...


@runtime_checkable
class TakesScreenshots(Protocol):
    """A session that can show the model an image of the page (``observe_screenshot``)."""

    async def observe_screenshot(self, request: ObserveScreenshotInput) -> ObserveScreenshotOutput:
        """A masked, downscaled image of the pinned page or one element."""
        ...


@runtime_checkable
class VisibleRetry(Protocol):
    """A session factory that can open a job's site in the standard, visible browser
    when the member runs headless (BF5: never a disguised browser)."""

    def prefer_visible(self, job: ApplyJob) -> bool:
        """Open ``job``'s site visibly from now on; False when that is not possible
        (not headless, turned off) or it already was."""
        ...


@runtime_checkable
class BlankPages(Protocol):
    """A session factory that remembers a job whose page the engine saw stay blank in
    the background (headless) browser: a loaded page that drew nothing (S3: the
    browser's own record, never the model's word)."""

    def blank_page_seen(self, job: ApplyJob, *, forget: bool = True) -> bool:
        """True when a session of ``job`` closed on such a page since the last call
        that forgot it; ``forget`` clears the record."""
        ...


@runtime_checkable
class AtsGate(Protocol):
    """Says whether the tailor/score loop is finished for ``job`` (C5-C7)."""

    async def ready(self, job: ApplyJob) -> bool:
        """True when the job's resume is the loop's chosen, parse-checked version."""
        ...


@runtime_checkable
class ApplyEvents(Protocol):
    """Lifecycle side effects of the session (E2, BF2, R3)."""

    async def submitted(self, job: ApplyJob, *, unplanned: bool, confirmation: str) -> None:
        """A confirmation was detected after a gated or an unplanned submit."""
        ...

    async def unknown(self, job: ApplyJob, *, detail: str) -> None:
        """Submit was pressed but no confirmation appeared (BF2 ``unknown``)."""
        ...

    async def parked(self, job: ApplyJob, info: ParkInfo) -> None:
        """The job must wait for the member."""
        ...

    async def already_submitted(self, job: ApplyJob) -> bool:
        """Tracker re-check right before Submit (A7): True when it already went out."""
        ...


@runtime_checkable
class AccountLookup(Protocol):
    """Portal accounts by host (BF4, B5)."""

    async def account_for(self, member_id: str, host: str) -> PortalAccount | None:
        """Return the member's account for ``host`` (or a parent domain), or None."""
        ...


@runtime_checkable
class FindsAccounts(Protocol):
    """An account lookup that can also look without ever creating one."""

    async def find(self, member_id: str, host: str) -> PortalAccount | None:
        """The member's stored account for ``host`` (or a parent domain), or None."""
        ...


@runtime_checkable
class KnowsSignUpEmail(Protocol):
    """An account lookup that knows the address a new account would sign up with, so an
    e-mail field can be filled without making an account (B3)."""

    async def sign_up_email(self, member_id: str) -> str | None:
        """The member's sign-up address, or None."""
        ...


@runtime_checkable
class ConfirmsAccounts(Protocol):
    """An account lookup that records when a site confirmed an engine-made account (B3):
    the gated session calls it after an engine-observed sign of it (a code the site sent
    to the member's mailbox was entered, or an application through it was confirmed)."""

    async def confirm(self, member_id: str, host: str) -> bool:
        """Mark the account kept under ``host`` confirmed; False when none or already."""
        ...


class ProvenanceAtsGate:
    """ATS gate backed by the opportunity record (C10): the resume that is about to be
    uploaded must be the one the loop recorded, and must have passed the parse check."""

    def __init__(self, store: OpportunityStore) -> None:
        self._store = store

    async def ready(self, job: ApplyJob) -> bool:
        """See :class:`AtsGate`."""
        check = job.resume.parse_check
        if check is not None and not check.passed:
            return False
        opp = await self._store.get(job.member_id, job.opportunity_id)
        if opp is None:
            return False
        return opp.resume_sha256 == job.resume.sha256 and opp.ats_score is not None


class StoreApplyEvents:
    """Writes session events to the :class:`OpportunityStore` (E2). Moves that the
    lifecycle does not allow from the current state are skipped, never forced (R3)."""

    def __init__(self, store: OpportunityStore, *, actor: str = "browser") -> None:
        self._store = store
        self._actor = actor

    async def _move(self, job: ApplyJob, target: LifecycleState, reason: str) -> None:
        opp = await self._store.get(job.member_id, job.opportunity_id)
        if opp is None or opp.state is target or not can_transition(opp.state, target):
            return
        await self._store.transition(
            job.member_id, job.opportunity_id, target, reason=reason, actor=self._actor
        )

    async def submitted(self, job: ApplyJob, *, unplanned: bool, confirmation: str) -> None:
        """See :class:`ApplyEvents`."""
        target = LifecycleState.SUBMITTED_UNPLANNED if unplanned else LifecycleState.SUBMITTED
        reason = "BF2 backstop: unplanned submit" if unplanned else "confirmed (BF2)"
        await self._move(job, target, f"{reason}: {confirmation}"[:500])

    async def unknown(self, job: ApplyJob, *, detail: str) -> None:
        """See :class:`ApplyEvents`."""
        await self._move(job, LifecycleState.UNKNOWN, f"submit not confirmed: {detail}"[:500])
        await self._store.park(
            job.member_id,
            job.opportunity_id,
            ParkInfo(
                reason=ParkReason.UNCONFIRMED_SUBMIT,
                detail=detail[:500],
                action="check the portal or your email for a confirmation",
            ),
        )

    async def parked(self, job: ApplyJob, info: ParkInfo) -> None:
        """See :class:`ApplyEvents`. The park records the engine version it happened
        under, so an engine fault is retried once the engine changed."""
        if info.engine_version is None:
            info = info.model_copy(update={"engine_version": current_engine_version()})
        await self._store.park(job.member_id, job.opportunity_id, info)

    async def already_submitted(self, job: ApplyJob) -> bool:
        """See :class:`ApplyEvents`."""
        opp = await self._store.get(job.member_id, job.opportunity_id)
        return opp is not None and (
            opp.state in POST_SUBMIT_STATES or opp.state is LifecycleState.UNKNOWN
        )


class VaultAccountService:
    """Portal accounts with passwords in the vault (BF4, SEC1); optional creation (B3).

    Creation is opt-in (autonomy ``account_creation``), keyed by
    :meth:`IdempotencyKey.for_account` and capped by ``account_creations_per_day``.
    ``persist`` stores a created account durably (the engine's portal account table);
    it runs before the creation is marked done, so a failure releases the key and
    removes the generated password instead of losing the account for good.
    """

    def __init__(
        self,
        secrets: SecretStore,
        policy: PolicyService,
        *,
        email: str | None = None,
        auto_create: bool = False,
        persist: Callable[[PortalAccount], Awaitable[object]] | None = None,
    ) -> None:
        self._secrets = secrets
        self._policy = policy
        self._email = email
        self._auto_create = auto_create
        self._persist = persist
        self._accounts: dict[tuple[str, str], PortalAccount] = {}

    def add(self, account: PortalAccount) -> None:
        """Register an existing account (imported from the vault index)."""
        self._accounts[(account.member_id, account.host.lower())] = account

    async def account_for(self, member_id: str, host: str) -> PortalAccount | None:
        """See :class:`AccountLookup`; creates one when ``auto_create`` is on."""
        found = await self.find(member_id, host)
        if found is not None:
            return found
        if self._auto_create and self._email:
            return await self.create(member_id, host.lower())
        return None

    async def find(self, member_id: str, host: str) -> PortalAccount | None:
        """See :class:`FindsAccounts` (in memory)."""
        host = host.lower()
        for (owner, acc_host), account in self._accounts.items():
            if owner == member_id and host_matches(host, acc_host):
                return account
        return None

    async def sign_up_email(self, member_id: str) -> str | None:
        """See :class:`KnowsSignUpEmail`."""
        del member_id
        return self._email

    async def create(
        self, member_id: str, host: str, *, recreate: bool = False
    ) -> PortalAccount | None:
        """Create a portal account record with a generated password (B3).

        The idempotency key makes a second creation for the same host a duplicate
        (refused, None). ``recreate``: the caller checked that no account is stored for
        ``host`` (the member removed an engine-made one, whose key is used up), so the
        next key of that host (``host#2``, ...) is taken instead; a creation still in
        flight keeps its key reserved, so two live accounts never come of it. Returns
        None when the policy refuses (autonomy off, cap reached, duplicate).
        """
        if self._email is None:
            return None
        key = (
            await self._free_key(member_id, host)
            if recreate
            else IdempotencyKey.for_account(member_id, host)
        )
        if key is None:
            return None
        request = SideEffectRequest(
            kind=SideEffectKind.CREATE_ACCOUNT,
            member_id=member_id,
            module=ModuleName.APPLY,
            idempotency_key=key,
            autonomy=AutonomyAction.ACCOUNT_CREATION,
            charges=[BudgetCharge(kind=BudgetKind.ACCOUNT_CREATIONS_PER_DAY)],
            reason=f"create portal account on {host}",
        )
        try:
            auth = await self._policy.authorize(request)
        except SnoozeHireError:
            return None
        ref = SecretRef(member_id=member_id, name=f"portal/{host}/password")
        account = PortalAccount(
            member_id=member_id,
            host=host,
            email=self._email,
            password_ref=ref,
            created_by_engine=True,
            confirmed=False,  # until the site confirms it (B3): see ConfirmsAccounts
        )
        try:
            await self._secrets.put(ref, SecretStr(new_portal_password()))
        except Exception:
            await self._policy.complete(auth, SideEffectOutcome.NOT_PERFORMED)
            raise
        if self._persist is not None:
            try:
                await self._persist(account)
            except Exception:
                with contextlib.suppress(Exception):
                    await self._secrets.delete(ref)
                await self._policy.complete(auth, SideEffectOutcome.NOT_PERFORMED)
                raise
        await self._policy.complete(auth, SideEffectOutcome.DONE)
        self.add(account)
        return account

    async def _free_key(self, member_id: str, host: str) -> IdempotencyKey | None:
        """The first account-creation key of ``host`` not used up yet (see
        :meth:`create`); None after :data:`_MAX_RECREATIONS` (something keeps removing)."""
        for generation in range(1, _MAX_RECREATIONS + 1):
            name = host if generation == 1 else f"{host}#{generation}"
            key = IdempotencyKey.for_account(member_id, name)
            if await self._policy.key_status(member_id, key) != "done":
                return key
        return None

    async def confirm(self, member_id: str, host: str) -> bool:
        """See :class:`ConfirmsAccounts` (in memory)."""
        key = (member_id, host.lower())
        account = self._accounts.get(key)
        if account is None or account.confirmed:
            return False
        self._accounts[key] = account.model_copy(update={"confirmed": True})
        return True
