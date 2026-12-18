"""Kill a worker in the middle of a write, and count what reached the system of record.

A write to an external system has a window in which nobody can know whether it happened:
the request was sent, and the process died before the answer was recorded. Retrying
blindly writes twice. Not retrying may write nothing.

The script kills a worker process at two points around the write and lets a second worker
finish the run:

``before the write was sent``
    The worker had claimed the write and died before sending it.

``after the CRM applied the write``
    The CRM has the change, and the worker died before the ledger recorded that.

In both cases the second worker does not guess. It waits until the dead worker's claim on
the write has expired, asks the CRM whether a write with this action's idempotency key
exists, and continues from the answer. The CRM receives the change exactly once.

Run it from the repository root::

    uv run python examples/write-back/crash_during_a_write.py
"""

from __future__ import annotations

import asyncio
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

from pydantic import BaseModel

from honeyguide.actions import ActionPlane, ActionRegistry, PlaneSettings, SimulatedCrm, Write
from honeyguide.core import END, START, Context, Graph, RunRecord, Scope
from honeyguide.core.db import connect
from honeyguide.runtime import Runtime, RuntimeSettings

SCOPE = Scope.system("acme")

actions = ActionRegistry()


class SetRating(BaseModel):
    lead_id: str
    rating: str


@actions.action("lead.set_rating", connector="crm", object_type="Lead", fields=["Rating"])
def set_rating(p: SetRating) -> Write:
    """Rate the lead hot, warm or cold."""
    return Write.update(p.lead_id, {"Rating": p.rating})


class State(BaseModel):
    lead_id: str
    outcome: str = ""


async def rate(ctx: Context, state: State) -> dict[str, Any]:
    result = await ctx.propose("lead.set_rating", {"lead_id": state.lead_id, "rating": "hot"})
    return {"outcome": result.status.value}


async def open_stack(workdir: Path) -> tuple[Runtime, ActionPlane, SimulatedCrm]:
    db = connect(f"sqlite:///{workdir / 'honeyguide.db'}")
    await db.open()
    crm = SimulatedCrm(db)
    # The defaults are a 30 second lease on a run and a 30 second claim on a write.
    # Short ones keep the demonstration quick.
    plane = ActionPlane(
        db,
        registry=actions,
        connectors={"crm": crm},
        settings=PlaneSettings(claim_seconds=3.0, write_timeout=2.0),
    )
    runtime = Runtime(
        db,
        actions=plane,
        connectors={"crm": crm},
        settings=RuntimeSettings(lease_seconds=2.0, heartbeat_seconds=0.5),
    )
    plane.connect(runtime)
    await runtime.migrate()
    await plane.migrate()
    await crm.migrate()
    graph = Graph("rate", State)
    graph.add_node("rate", rate)
    graph.add_edge(START, "rate")
    graph.add_edge("rate", END)
    runtime.register(graph)
    return runtime, plane, crm


async def start_run(runtime: Runtime) -> RunRecord:
    return await runtime.start("rate", {"lead_id": "L1"}, scope=SCOPE, idempotency_key="rate-L1")


async def prepare(workdir: Path) -> None:
    runtime, _, crm = await open_stack(workdir)
    await crm.seed("acme", "Lead", "L1", {"Company": "Initech", "Rating": "cold"})
    await start_run(runtime)
    await runtime.db.close()


async def first_worker(workdir: Path) -> None:
    """Runs in the child process. It never returns: the armed crash point kills the process."""
    runtime, _, _ = await open_stack(workdir)
    record = await start_run(runtime)
    await runtime.drive(record.run_id)


async def second_worker(workdir: Path) -> None:
    runtime, plane, crm = await open_stack(workdir)
    record = await start_run(runtime)
    worker = runtime.worker()
    running = asyncio.create_task(worker.run())
    try:
        final = await runtime.wait(record.run_id, timeout=60)
    finally:
        worker.request_stop()
        await running
    assert final.result is not None
    print(f"second worker: run {final.status.value}, action {final.result['outcome']}")

    (action,) = await plane.list_actions(scope=SCOPE)
    stages = [event.stage for event in await plane.history(action.action_id)]
    print(f"how the ledger got there: {' > '.join(stages)}")
    lead = await crm.get("acme", "Lead", "L1")
    assert lead is not None
    print(f"the lead's rating: {lead.get('Rating')}")
    print(f"writes the CRM received: {await crm.write_count('acme', 'Lead', 'L1')}")
    await runtime.db.close()


def scenario(title: str, crash_point: str) -> None:
    workdir = Path(tempfile.mkdtemp(prefix="honeyguide-"))
    print(f"\n== The worker dies {title} ==")
    asyncio.run(prepare(workdir))
    child = subprocess.run(  # noqa: S603 - runs this script again with a fixed argument list
        [sys.executable, __file__, "--first-worker", str(workdir)],
        env={**os.environ, "HONEYGUIDE_CRASHPOINT": crash_point},
        check=False,
    )
    print(f"first worker: killed (exit code {child.returncode})")
    asyncio.run(second_worker(workdir))


def main() -> None:
    scenario("before the write was sent", "actions.before_write")
    scenario("after the CRM applied the write", "actions.after_write")


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--first-worker":
        asyncio.run(first_worker(Path(sys.argv[2])))
    else:
        main()
