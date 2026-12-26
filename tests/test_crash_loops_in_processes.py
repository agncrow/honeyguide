"""A run that kills every worker process that takes it up, and the runs that share those workers.

The tests of the runtime raise an exception where a worker would die. Here a node ends the
process, and every run at work in that process goes down with it. The run that did it must
have failed in the end, after as many workers as the settings allow, and the runs beside
it must have completed.

The worker process is this file, run as a script.
"""

from __future__ import annotations

import asyncio
import os
import sys
import time
import uuid
from asyncio.subprocess import PIPE, STDOUT
from pathlib import Path
from typing import Any

import pytest
from pydantic import BaseModel

from honeyguide.core import END, START, Context, Graph, RunStatus, Scope, SyncContext, step
from honeyguide.core.db import Database, connect
from honeyguide.core.testing import PG_DSN_ENV
from honeyguide.runtime import Runtime, RuntimeSettings

EXIT_CODE = 9
SCOPE = Scope.system("acme")


class Job(BaseModel):
    result: str = ""


@step
async def ask() -> str:
    await asyncio.sleep(0.5)
    return "an answer"


async def talk(ctx: Context, state: Job) -> dict[str, Any]:
    return {"result": await ask(ctx)}


def compute(ctx: SyncContext, state: Job) -> dict[str, Any]:
    time.sleep(0.5)
    return {"result": "a number"}


async def kill(ctx: Context, state: Job) -> dict[str, Any]:
    await asyncio.sleep(0.1)  # the other runs are at work by now
    os._exit(EXIT_CODE)


def build(database: Database) -> Runtime:
    settings = RuntimeSettings(lease_seconds=0.6, heartbeat_seconds=0.2, max_run_restarts=3)
    runtime = Runtime(database, settings=settings)
    for node in (talk, compute, kill):
        graph = Graph(node.__name__, Job)
        graph.add_node("work", node)
        graph.add_edge(START, "work")
        graph.add_edge("work", END)
        runtime.register(graph)
    return runtime


def open_database(url: str, schema: str) -> Database:
    return connect(url, schema=schema) if schema else connect(url)


async def work(url: str, schema: str) -> None:
    async with open_database(url, schema) as database:
        await build(database).worker(poll_interval=0.02).run()


KINDS = [
    pytest.param("sqlite", id="sqlite"),
    pytest.param(
        "postgres",
        id="postgres",
        marks=[
            pytest.mark.postgres,
            pytest.mark.skipif(not os.environ.get(PG_DSN_ENV), reason=f"{PG_DSN_ENV} is not set"),
        ],
    ),
]


@pytest.mark.crash
@pytest.mark.parametrize("kind", KINDS)
async def test_a_run_that_kills_its_workers_is_stopped_and_the_runs_beside_it_finish(
    kind: str, tmp_path: Path
) -> None:
    if kind == "postgres":
        url, schema = os.environ[PG_DSN_ENV], f"hgloop_{uuid.uuid4().hex[:12]}"
    else:
        url, schema = f"sqlite:///{tmp_path / 'runs.db'}", ""
    exits: list[int | None] = []
    printed: list[str] = []

    async def keep_a_worker_running() -> None:
        while True:
            worker = await asyncio.create_subprocess_exec(
                sys.executable, __file__, url, schema, stdout=PIPE, stderr=STDOUT
            )
            try:
                printed.append((await worker.communicate())[0].decode())
            except asyncio.CancelledError:
                worker.kill()
                await worker.wait()
                raise
            exits.append(worker.returncode)

    async with open_database(url, schema) as database, asyncio.timeout(90):
        runtime = build(database)
        await runtime.migrate()
        ids = {
            workflow: [(await runtime.start(workflow, scope=SCOPE)).run_id for _ in range(count)]
            for workflow, count in (("talk", 3), ("kill", 1), ("compute", 3))
        }
        workers = asyncio.create_task(keep_a_worker_running())
        try:
            (killer,) = [await runtime.wait(run_id) for run_id in ids["kill"]]
            beside = [await runtime.wait(run_id) for run_id in (*ids["talk"], *ids["compute"])]
        finally:
            workers.cancel()
            await asyncio.wait([workers])
            if schema:
                await database.execute(f'DROP SCHEMA "{schema}" CASCADE')

    assert killer.status is RunStatus.FAILED, printed
    assert killer.error is not None and killer.error["type"] == "WorkerCrashLoop"
    assert exits == [EXIT_CODE] * 3, printed
    assert [run.status for run in beside] == [RunStatus.COMPLETED] * 6, printed
    assert [run.state["result"] for run in beside] == ["an answer"] * 3 + ["a number"] * 3


if __name__ == "__main__":
    asyncio.run(work(*sys.argv[1:3]))
