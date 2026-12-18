"""Kill a worker in the middle of a run and let another worker finish the run.

The script starts a child process that executes a workflow and is killed part of the way
through, the way a machine failure or an out-of-memory kill would end it. A second worker
then takes the run over and finishes it from the journal.

Run it from the repository root::

    uv run python examples/quickstart/crash_and_resume.py

It runs two scenarios:

``after the step was journaled``
    The worker dies after the first step finished and its result reached the journal.
    The second worker does not execute that step again.

``while the step was in flight``
    The worker dies after the first step did its work but before the result reached the
    journal. Nobody can know that the work was done, so the second worker executes the
    step again. This is why a step should be idempotent, and why a write to an external
    system goes through the action plane instead of a step.
"""

from __future__ import annotations

import asyncio
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Annotated, Any

from pydantic import BaseModel

from honeyguide.core import END, START, Context, Graph, RunRecord, Scope, append, step
from honeyguide.runtime import Runtime, RuntimeSettings

SCOPE = Scope.system("acme")


class State(BaseModel):
    order_id: str
    effects_file: str
    log: Annotated[list[str], append] = []


def record_effect(effects_file: str, line: str) -> None:
    """Append to a file that stands in for the outside world."""
    with Path(effects_file).open("a") as handle:
        handle.write(line + "\n")


@step
async def reserve_stock(order_id: str, effects_file: str) -> str:
    record_effect(effects_file, f"reserved stock for {order_id}")
    return f"reservation-{order_id}"


@step
async def email_customer(order_id: str, effects_file: str) -> str:
    record_effect(effects_file, f"emailed the customer about {order_id}")
    return "sent"


async def fulfil(ctx: Context, state: State) -> dict[str, Any]:
    reservation = await reserve_stock(ctx, state.order_id, state.effects_file)
    receipt = await email_customer(ctx, state.order_id, state.effects_file)
    return {"log": [reservation, receipt]}


def build_graph() -> Graph[State]:
    graph = Graph("fulfil", State)
    graph.add_node("fulfil", fulfil)
    graph.add_edge(START, "fulfil")
    graph.add_edge("fulfil", END)
    return graph


async def open_runtime(workdir: Path) -> Runtime:
    # The default lease is 30 seconds. A short one keeps the demonstration quick.
    settings = RuntimeSettings(lease_seconds=2.0, heartbeat_seconds=0.5)
    runtime = await Runtime.open(f"sqlite:///{workdir / 'journal.db'}", settings=settings)
    await runtime.migrate()
    runtime.register(build_graph())
    return runtime


# --8<-- [start:workers]
async def start_order(runtime: Runtime, workdir: Path) -> RunRecord:
    # The idempotency key makes the request safe to repeat: the second call returns the same run.
    return await runtime.start(
        "fulfil",
        {"order_id": "A-100", "effects_file": str(workdir / "effects.log")},
        scope=SCOPE,
        idempotency_key="order-A-100",
    )


async def first_worker(workdir: Path) -> None:
    """Runs in the child process. It never returns: the armed crash point kills the process."""
    runtime = await open_runtime(workdir)
    record = await start_order(runtime, workdir)
    await runtime.drive(record.run_id)


async def second_worker(workdir: Path) -> RunRecord:
    """Take over the run once the dead worker's lease has expired, and finish it."""
    runtime = await open_runtime(workdir)
    record = await start_order(runtime, workdir)
    worker = runtime.worker()
    running = asyncio.create_task(worker.run())
    try:
        return await runtime.wait(record.run_id, timeout=60)
    finally:
        worker.request_stop()
        await running
        await runtime.close()


# --8<-- [end:workers]


def scenario(title: str, crash_point: str) -> list[str]:
    workdir = Path(tempfile.mkdtemp(prefix="honeyguide-"))
    print(f"\n== The worker dies {title} ==")
    child = subprocess.run(  # noqa: S603 - runs this script again with a fixed argument list
        [sys.executable, __file__, "--first-worker", str(workdir)],
        env={**os.environ, "HONEYGUIDE_CRASHPOINT": crash_point},
        check=False,
    )
    print(f"first worker: killed (exit code {child.returncode})")

    record = asyncio.run(second_worker(workdir))
    print(
        f"second worker: run {record.status.value}, result log {record.result['log'] if record.result else None}"
    )

    effects = (workdir / "effects.log").read_text().splitlines()
    print("what happened in the outside world:")
    for line in effects:
        print(f"  {line}")
    return effects


def main() -> None:
    journaled = scenario("after the step was journaled", "runtime.after_call_completed")
    in_flight = scenario("while the step was in flight", "runtime.after_call_executed")
    print()
    print(f"journaled step ran {journaled.count('reserved stock for A-100')} time(s)")
    print(f"in-flight step ran {in_flight.count('reserved stock for A-100')} time(s)")


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--first-worker":
        asyncio.run(first_worker(Path(sys.argv[2])))
    else:
        main()
