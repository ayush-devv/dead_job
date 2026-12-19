"""The member's daily 5-minute to-do: the human-only work, batched (plan item 7).

Some parks only the member can clear: CAPTCHAs and bot walls on LinkedIn and Naukri
(never solved by the engine; elsewhere the engine retries or skips them itself and the
member is not called in, :func:`~.cooldown.engine_handles`), sign-ins the engine has no account for, submits the engine could not
confirm, and sites outside a job's pinned hosts waiting for approval. Instead of one alert
per park, the ``human_todo`` schedule (every morning by default) sends **one**
notification listing them, grouped, and nothing when the list is empty. The console's
Needs attention page shows the same list at the top (:func:`build_todo` serves both).
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Sequence
from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field

from snoozehire.contracts._base import MemberId, utc_now
from snoozehire.contracts.connectors import Notification, NotificationKind, Notifier, Priority
from snoozehire.contracts.jobs import LifecycleState, Opportunity, OpportunityStore, ParkReason
from snoozehire.vault.accounts import account_host

from .cooldown import engine_handles

__all__ = ["DailyTodo", "HumanTodo", "TodoItem", "build_todo", "sign_in_command", "todo_text"]

_log = logging.getLogger(__name__)

_WALLS = frozenset({ParkReason.CAPTCHA, ParkReason.BOT_WALL})
_SIGN_IN = frozenset({ParkReason.SIGN_IN_REQUIRED, ParkReason.TWO_FACTOR})
_APPROVAL = frozenset({ParkReason.SITE_NOT_ALLOWED})
_MAX_BODY = 4000
_MAX_LISTED = 500


class TodoItem(BaseModel):
    """One line of the to-do: the jobs it covers, the site, and how to clear it."""

    model_config = ConfigDict(frozen=True)

    site: str
    jobs: list[str] = Field(default_factory=list[str])
    link: str | None = None
    command: str | None = None


class HumanTodo(BaseModel):
    """The member's human-only work, grouped."""

    walls: list[TodoItem] = Field(default_factory=list[TodoItem])
    """CAPTCHA or bot wall on LinkedIn or Naukri: open the link (one per job)."""
    sign_ins: list[TodoItem] = Field(default_factory=list[TodoItem])
    """A site needs the member's account: one per site, with the command to add it."""
    unconfirmed: list[TodoItem] = Field(default_factory=list[TodoItem])
    """Submits the engine could not confirm: check the mailbox (one per job)."""
    approvals: list[TodoItem] = Field(default_factory=list[TodoItem])
    """Sites outside the job's pinned hosts, waiting to be allowed (one per site)."""

    @property
    def empty(self) -> bool:
        """True when there is nothing for the member to do."""
        return not (self.walls or self.sign_ins or self.unconfirmed or self.approvals)

    @property
    def count(self) -> int:
        """How many lines the to-do has."""
        return len(self.walls) + len(self.sign_ins) + len(self.unconfirmed) + len(self.approvals)


def sign_in_command(member_id: str, host: str) -> str:
    """The exact command that stores the member's account for ``host`` (BF4, B5)."""
    member = "" if member_id == "local" else f" --member {member_id}"
    return f"snoozehire vault account add {host} --email <your sign-in email>{member}"


def _label(opp: Opportunity) -> str:
    return f"{opp.posting.company}: {opp.posting.title}"


def _host(opp: Opportunity) -> str:
    try:
        return account_host(opp.posting.apply_route.url or "")
    except ValueError:
        return ""


def _link(opp: Opportunity) -> str | None:
    """The job's apply link, only as a plain web link (it is shown as a link)."""
    url = opp.posting.apply_route.url or ""
    return url if url.lower().startswith(("https://", "http://")) else None


def _grouped(items: dict[str, TodoItem], site: str, job: str, **extra: str | None) -> None:
    found = items.get(site)
    if found is None:
        items[site] = TodoItem(site=site, jobs=[job], **extra)
    else:
        jobs = found.jobs if job in found.jobs else [*found.jobs, job]
        items[site] = found.model_copy(
            update={"jobs": jobs, "command": found.command or extra.get("command")}
        )


def build_todo(
    member_id: str, parked: Sequence[Opportunity], unknown: Sequence[Opportunity] = ()
) -> HumanTodo:
    """The to-do from the member's parked jobs and unconfirmed (``unknown``) submits."""
    todo = HumanTodo()
    sign_ins: dict[str, TodoItem] = {}
    approvals: dict[str, TodoItem] = {}
    seen: set[str] = set()
    for opp in parked:
        info = opp.parked
        if info is None:
            continue
        host = _host(opp)
        if info.reason in _WALLS:
            if engine_handles(opp):
                continue  # retried after a rest or skipped: nothing for the member
            todo.walls.append(TodoItem(site=host, jobs=[_label(opp)], link=_link(opp)))
        elif info.reason in _SIGN_IN and host:
            # Only a missing account has a command; a two-factor stop needs the member
            # at the site, not a new account.
            command = (
                sign_in_command(member_id, host)
                if info.reason is ParkReason.SIGN_IN_REQUIRED
                else None
            )
            _grouped(sign_ins, host, _label(opp), command=command)
        elif info.reason in _APPROVAL:
            _grouped(approvals, info.host or host, _label(opp))
        elif info.reason is ParkReason.UNCONFIRMED_SUBMIT or opp.state is LifecycleState.UNKNOWN:
            todo.unconfirmed.append(TodoItem(site=host, jobs=[_label(opp)]))
            seen.add(opp.id)
    for opp in unknown:
        if opp.id not in seen and opp.parked is None:
            todo.unconfirmed.append(TodoItem(site=_host(opp), jobs=[_label(opp)]))
    todo.sign_ins = list(sign_ins.values())
    todo.approvals = list(approvals.values())
    return todo


def todo_text(todo: HumanTodo) -> str:
    """The to-do as plain text for the notification (at most 4000 characters)."""
    parts: list[str] = []
    if todo.walls:
        parts.append("CAPTCHA or bot check (apply by hand at the link):")
        parts += [f"- {', '.join(i.jobs)}: {i.link or i.site}" for i in todo.walls]
    if todo.sign_ins:
        parts.append("Sign-in needed (add your account, then resume in Needs attention):")
        parts += [
            f"- {i.site} ({', '.join(i.jobs)})"
            + (f": {i.command}" if i.command else ": sign in there yourself")
            for i in todo.sign_ins
        ]
    if todo.unconfirmed:
        parts.append("Check your email: did these applications go out?")
        parts += [f"- {', '.join(i.jobs)}" for i in todo.unconfirmed]
    if todo.approvals:
        parts.append("Sites waiting for your approval (Needs attention):")
        parts += [f"- {i.site} ({', '.join(i.jobs)})" for i in todo.approvals]
    text = "\n".join(parts)
    if len(text) > _MAX_BODY:
        text = text[: _MAX_BODY - 40].rsplit("\n", 1)[0] + "\n... more in Needs attention"
    return text


class DailyTodo:
    """The ``human_todo`` schedule's runner: one notification a day, none when empty."""

    def __init__(
        self,
        store: OpportunityStore,
        notifier: Notifier | None,
        *,
        clock: Callable[[], datetime] = utc_now,
    ) -> None:
        self._store = store
        self._notifier = notifier
        self._clock = clock

    async def build(self, member_id: MemberId) -> HumanTodo:
        """The member's to-do right now."""
        parked = await self._store.list_for_member(member_id, parked=True, limit=_MAX_LISTED)
        unknown = await self._store.list_for_member(
            member_id, states=[LifecycleState.UNKNOWN], parked=False, limit=_MAX_LISTED
        )
        return build_todo(member_id, parked, unknown)

    async def tick(self, member_id: MemberId, scheduled_at: datetime) -> HumanTodo | None:
        """Send the day's to-do; None (nothing to do) when the list is empty."""
        todo = await self.build(member_id)
        if todo.empty:
            return None
        if self._notifier is None:
            _log.info("human to-do for %s: %d item(s), no notifier", member_id, todo.count)
            return todo
        day = scheduled_at.date().isoformat()
        await self._notifier.notify(
            Notification(
                member_id=member_id,
                kind=NotificationKind.ACTION_NEEDED,
                priority=Priority.HIGH,
                title=f"Your 5-minute to-do: {todo.count} thing(s) only you can do",
                body=todo_text(todo),
                dedupe_key=f"human-todo:{member_id}:{day}",
                created_at=self._clock(),
            )
        )
        return todo
