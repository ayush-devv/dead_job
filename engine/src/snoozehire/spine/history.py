"""Erase one member's durable workflow history from the DBOS system database (PV4).

DBOS keeps every workflow's inputs and every step's output so a crashed run resumes
(H3). For a job that includes the member's config, fact bank, contact details, the job
description and tailored resume text. ``snoozehire store delete`` therefore deletes the
member's workflows here too: their job workflows (``job:<member>:...``), their scheduled
ticks (``sched-<member>:<module>-...``) and their schedules. A workflow is only deleted
when its own input names the member, so a member ID that is a prefix of another one
never takes the other's history with it.

The engine keeps DBOS in its own database by default (``sync_url`` of the engine URL);
when DBOS never ran there, there is nothing to delete and nothing is created.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any, cast

import sqlalchemy as sa
from dbos import DBOSClient
from sqlalchemy.exc import SQLAlchemyError

from snoozehire.contracts._base import MemberId

from .dbos_runtime import job_workflow_prefix, schedule_name
from .runtime import ScheduledModule

__all__ = ["purge_member_workflows"]

_STATUS_TABLE = "workflow_status"


def _has_history(url: str) -> bool:
    """True when the database holds DBOS system tables (any schema DBOS uses)."""
    engine = sa.create_engine(url)
    try:
        inspector = sa.inspect(engine)
        if inspector.has_table(_STATUS_TABLE):
            return True
        try:
            return inspector.has_table(_STATUS_TABLE, schema="dbos")
        except SQLAlchemyError:
            return False
    finally:
        engine.dispose()


def _names_member(value: object, member_id: MemberId) -> bool:
    if value == member_id:
        return True
    if isinstance(value, Mapping):
        return cast("Mapping[str, object]", value).get("member_id") == member_id
    return False


def _belongs(inputs: object, member_id: MemberId) -> bool:
    """True when a workflow's input names ``member_id``: the job workflow's first
    argument, or the tick workflow's schedule context."""
    if not isinstance(inputs, Mapping):
        return False
    data = cast("Mapping[str, Any]", inputs)
    args = cast("Sequence[object]", data.get("args") or ())
    kwargs = cast("Mapping[str, object]", data.get("kwargs") or {})
    return any(_names_member(v, member_id) for v in (*args, *kwargs.values()))


def purge_member_workflows(system_database_url: str, member_id: MemberId) -> int:
    """Delete ``member_id``'s workflows (inputs, step outputs, results) and schedules
    from the DBOS system database at ``system_database_url`` (a sync SQLAlchemy URL);
    returns how many workflows were deleted. Run it while the member's jobs are not
    running (the kill switch, or the engine stopped)."""
    if not _has_history(system_database_url):
        return 0
    client = DBOSClient(system_database_url=system_database_url)
    try:
        prefixes = [job_workflow_prefix(member_id), f"sched-{member_id}:"]
        rows = client.list_workflows(
            workflow_id_prefix=prefixes, load_input=True, load_output=False
        )
        ids = [row.workflow_id for row in rows if _belongs(row.input, member_id)]
        if ids:
            client.delete_workflows(ids, delete_children=True)
        for module in ScheduledModule:
            client.delete_schedule(schedule_name(member_id, module))
        return len(ids)
    finally:
        client.destroy()
