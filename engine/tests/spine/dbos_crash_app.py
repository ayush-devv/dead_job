"""A tiny DBOS app for the crash-recovery test (H3), run in a subprocess.

``python -m tests.spine.dbos_crash_app <sqlite-file> <work-dir> start|recover``

* ``start`` launches DBOS and runs a two-step workflow; step two kills the process
  hard (``os._exit``, like ``kill -9``) the first time it runs.
* ``recover`` launches DBOS again on the same database. DBOS recovers the pending
  workflow: step one is **not** run again (its result is replayed from the
  checkpoint), step two runs, and the result is printed as JSON.

Every step appends its name to ``<work-dir>/steps.log``.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
from pathlib import Path
from typing import cast

from dbos import DBOS, DBOSConfig, SetWorkflowID, WorkflowHandleAsync

from snoozehire.spine.dbos_runtime import DbosStepRunner
from snoozehire.spine.steps import JsonDict

WORKFLOW_ID = "snoozehire-test-crash-1"
_work = Path(".")


def _log(name: str) -> None:
    with (_work / "steps.log").open("a", encoding="utf-8") as fh:
        fh.write(name + "\n")


async def _one() -> JsonDict:
    _log("one")
    return {"one": 1}


async def _two() -> JsonDict:
    flag = _work / "crashed.flag"
    if not flag.exists():
        flag.write_text("x", encoding="utf-8")
        os._exit(9)  # simulate kill -9 in the middle of the workflow
    _log("two")
    return {"two": 2}


@DBOS.workflow(name="snoozehire_test.crashy")
async def crashy() -> JsonDict:
    runner = DbosStepRunner()
    first = await runner.run("one", _one)
    second = await runner.run("two", _two)
    return {**first, **second}


async def main(db: str, phase: str) -> int:
    config = cast(
        "DBOSConfig",
        {
            "name": "snoozehire-crash-test",
            "system_database_url": f"sqlite:///{db}",
            "log_level": "ERROR",
        },
    )
    DBOS(config=config)
    DBOS.launch()
    try:
        if phase == "start":
            with SetWorkflowID(WORKFLOW_ID):
                handle = await DBOS.start_workflow_async(crashy)
            await handle.get_result()
            return 1  # unreachable: step two exits the process
        handle = cast(
            "WorkflowHandleAsync[JsonDict]", await DBOS.retrieve_workflow_async(WORKFLOW_ID)
        )
        print(json.dumps(await handle.get_result()))
        return 0
    finally:
        DBOS.destroy()


if __name__ == "__main__":
    _work = Path(sys.argv[2])
    raise SystemExit(asyncio.run(main(sys.argv[1], sys.argv[3])))
