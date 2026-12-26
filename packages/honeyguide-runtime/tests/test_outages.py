"""A database that is away for a moment: the run goes on from its journal once it is back."""

from __future__ import annotations

import asyncio
import sqlite3
from typing import Annotated, Any

import pytest
from pydantic import BaseModel

from honeyguide.core import END, START, Context, Graph, RetryPolicy, RunStatus, Scope, append, step
from honeyguide.core.clock import FakeClock
from honeyguide.core.db import Database
from honeyguide.core.errors import CallFailedError
from honeyguide.runtime import Runtime, RuntimeSettings

SCOPE = Scope.system("tenant-a")


class State(BaseModel):
    notes: Annotated[list[str], append] = []


def one_node(name: str, node: Any) -> Graph[State]:
    graph = Graph(name, State)
    graph.add_node("work", node)
    graph.add_edge(START, "work")
    graph.add_edge("work", END)
    return graph


def connection_lost(db: Database) -> Exception:
    """What the driver raises when the connection breaks in the middle of a statement."""
    if db.dialect == "postgres":
        import asyncpg

        return asyncpg.ConnectionDoesNotExistError("connection was closed in the middle of operation")
    error = sqlite3.OperationalError("database is locked")
    error.sqlite_errorname = "SQLITE_BUSY"
    return error


class Outage:
    """Makes the writes of one type of journal event fail for a while."""

    def __init__(self, runtime: Runtime, monkeypatch: pytest.MonkeyPatch, event: str, times: int = 1) -> None:
        self.left = times
        append_many = runtime.store.append_many

        async def failing(lease: Any, events: Any) -> Any:
            if self.left and any(item.type == event for item in events):
                self.left -= 1
                raise connection_lost(runtime.db)
            return await append_many(lease, events)

        monkeypatch.setattr(runtime.store, "append_many", failing)


async def finish(runtime: Runtime, run_id: str) -> Any:
    """Execute the run the way a worker does, until it ends."""
    worker = runtime.worker(poll_interval=0.01, run_schedules=False)
    task = asyncio.create_task(worker.run(grace_seconds=1))
    try:
        for _ in range(500):
            record = await runtime.get(run_id)
            if record.status.terminal:
                return record
            await asyncio.sleep(0.01)
            clock = runtime.clock
            assert isinstance(clock, FakeClock)
            clock.advance(1.0)
        raise AssertionError(f"the run did not end: {record.status}")
    finally:
        worker.request_stop()
        await asyncio.wait_for(task, timeout=5)


@pytest.mark.parametrize("event", ["call.started", "call.completed", "node.completed"])
async def test_a_lost_connection_does_not_fail_the_run(
    runtime: Runtime, monkeypatch: pytest.MonkeyPatch, event: str
) -> None:
    calls: list[str] = []

    @step
    async def charge() -> str:
        calls.append("charge")
        return "charged"

    async def work(ctx: Context, state: State) -> dict[str, Any]:
        return {"notes": [await charge(ctx)]}

    runtime.register(one_node("blip", work))
    started = await runtime.start("blip", {}, scope=SCOPE)
    outage = Outage(runtime, monkeypatch, event)

    record = await finish(runtime, started.run_id)

    assert outage.left == 0
    assert record.status is RunStatus.COMPLETED
    assert record.state["notes"] == ["charged"]
    assert calls == ["charge"] * (2 if event == "call.completed" else 1)


async def test_a_node_that_catches_every_error_does_not_go_on_after_an_outage(
    runtime: Runtime, monkeypatch: pytest.MonkeyPatch
) -> None:
    """To the node an outage looks like a failed step. If it went on with its fallback, the
    journal would say that the step has no result and that the fallback ran."""
    fallbacks: list[str] = []

    @step
    async def ask() -> str:
        return "the answer"

    @step
    async def fall_back() -> str:
        fallbacks.append("fall_back")
        return "a guess"

    async def work(ctx: Context, state: State) -> dict[str, Any]:
        try:
            return {"notes": [await ask(ctx)]}
        except Exception:
            return {"notes": [await fall_back(ctx)]}

    runtime.register(one_node("catcher", work))
    started = await runtime.start("catcher", {}, scope=SCOPE)
    Outage(runtime, monkeypatch, "call.completed")

    record = await finish(runtime, started.run_id)

    assert record.status is RunStatus.COMPLETED
    assert record.state["notes"] == ["the answer"]
    assert fallbacks == []


async def test_a_driver_error_inside_a_step_is_a_failure_of_the_step(runtime: Runtime) -> None:
    """A step has a database of its own. When that is away, it is the step that failed."""

    @step(retry=RetryPolicy.none())
    async def read_elsewhere() -> str:
        raise connection_lost(runtime.db)

    async def work(ctx: Context, state: State) -> dict[str, Any]:
        try:
            return {"notes": [await read_elsewhere(ctx)]}
        except CallFailedError as exc:
            return {"notes": [exc.error_type]}

    runtime.register(one_node("elsewhere", work))

    record = await runtime.run("elsewhere", {}, scope=SCOPE)

    assert record.status is RunStatus.COMPLETED
    assert record.state["notes"] == [type(connection_lost(runtime.db)).__name__]


async def test_a_run_driven_in_this_process_goes_back_to_the_queue_after_an_error(
    runtime: Runtime, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def work(ctx: Context, state: State) -> dict[str, Any]:
        await ctx.now()
        return {"notes": ["done"]}

    runtime.register(one_node("handed-back", work))
    started = await runtime.start("handed-back", {}, scope=SCOPE)
    Outage(runtime, monkeypatch, "call.completed")

    with pytest.raises(type(connection_lost(runtime.db))):
        await runtime.drive(started.run_id)

    assert (await runtime.get(started.run_id)).status is RunStatus.QUEUED
    # Without waiting for a lease to expire.
    assert (await runtime.drive(started.run_id)).status is RunStatus.COMPLETED


async def test_a_run_whose_caller_gives_up_goes_back_to_the_queue(runtime: Runtime) -> None:
    waits = {"on": True}

    async def work(ctx: Context, state: State) -> dict[str, Any]:
        if waits["on"]:
            await asyncio.sleep(30)
        return {"notes": ["done"]}

    runtime.register(one_node("impatient", work))
    started = await runtime.start("impatient", {}, scope=SCOPE)

    with pytest.raises(TimeoutError):
        await asyncio.wait_for(runtime.drive(started.run_id), timeout=0.1)

    assert (await runtime.get(started.run_id)).status is RunStatus.QUEUED
    waits["on"] = False
    assert (await runtime.drive(started.run_id)).status is RunStatus.COMPLETED


@pytest.mark.parametrize("lost", ["claim", "release"])
async def test_a_lease_that_its_worker_does_not_know_of_runs_out(
    runtime: Runtime, fake_clock: FakeClock, monkeypatch: pytest.MonkeyPatch, lost: str
) -> None:
    """The connection broke before the answer to a claim arrived, or before a run was given
    back. The heartbeat renewed that lease with the others, so nobody went on with the run
    for as long as the worker lived."""

    async def work(ctx: Context, state: State) -> dict[str, Any]:
        return {"notes": ["done"]}

    runtime.register(one_node("orphan", work))
    started = await runtime.start("orphan", {}, scope=SCOPE)
    worker = runtime.worker(run_schedules=False)
    claim = runtime.store.claim

    async def unanswered(*args: Any, **kwargs: Any) -> Any:
        if lost == "claim":
            await claim(*args, **kwargs)
        raise connection_lost(runtime.db)

    with monkeypatch.context() as patch:
        patch.setattr(runtime.store, lost, unanswered)
        if lost == "claim":
            with pytest.raises(type(connection_lost(runtime.db))):
                await worker._claim_more()
        else:
            outage = Outage(runtime, patch, "node.completed")
            await worker.run_once()
            assert outage.left == 0
    stored = await runtime.store.get_run(started.run_id)
    assert (stored.record.status, stored.lease_owner) == (RunStatus.RUNNING, worker.owner)

    for _ in range(5):
        fake_clock.advance(10)
        await worker._heartbeat()

    assert [lease.run_id for lease in await claim("other", limit=1, lease_seconds=30)] == [started.run_id]


async def test_leases_are_renewed_while_a_worker_that_stops_waits_for_its_runs(db: Database) -> None:
    """The heartbeat ended first, so with a long ``--grace`` another worker took over a run
    that was still at work here, and its calls were made twice."""
    clock = FakeClock()
    settings = RuntimeSettings(heartbeat_seconds=0.01, lease_seconds=30)
    runtime = Runtime(db, clock=clock, settings=settings)
    await runtime.migrate()
    reached, gate = asyncio.Event(), asyncio.Event()

    async def work(ctx: Context, state: State) -> dict[str, Any]:
        reached.set()
        await gate.wait()
        return {"notes": ["done"]}

    runtime.register(one_node("slow", work))
    started = await runtime.start("slow", {}, scope=SCOPE)
    worker = runtime.worker(poll_interval=0.01, run_schedules=False)
    task = asyncio.create_task(worker.run(grace_seconds=60))
    try:
        await asyncio.wait_for(reached.wait(), timeout=5)
        worker.request_stop()
        for _ in range(5):
            clock.advance(10)
            await asyncio.sleep(0.05)
            assert await runtime.store.claim("other", limit=1, lease_seconds=30) == []
    finally:
        gate.set()
        await asyncio.wait_for(task, timeout=5)

    record = await runtime.get(started.run_id)
    assert (record.status, record.attempts) == (RunStatus.COMPLETED, 1)


async def test_a_heartbeat_that_fails_does_not_stop_the_heartbeats(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The first error used to end them, so a long run lost its lease to another worker."""
    runtime = Runtime(db, settings=RuntimeSettings(heartbeat_seconds=0.02, lease_seconds=30))
    await runtime.migrate()
    beats: list[str] = []

    async def work(ctx: Context, state: State) -> dict[str, Any]:
        for _ in range(500):
            if len(beats) >= 3:
                return {"notes": ["still here"]}
            await asyncio.sleep(0.01)
        return {"notes": ["no heartbeats"]}

    runtime.register(one_node("beating", work))
    heartbeat = runtime.store.heartbeat

    async def shaky(owner: str, *, lease_seconds: float) -> Any:
        beats.append(owner)
        if len(beats) == 1:
            raise connection_lost(db)
        return await heartbeat(owner, lease_seconds=lease_seconds)

    monkeypatch.setattr(runtime.store, "heartbeat", shaky)

    record = await runtime.run("beating", {}, scope=SCOPE)

    assert record.state["notes"] == ["still here"]


async def test_a_run_that_another_worker_took_over_is_stopped_here(db: Database) -> None:
    settings = RuntimeSettings(heartbeat_seconds=0.02, lease_seconds=30)
    clock = FakeClock()
    runtime = Runtime(db, clock=clock, settings=settings)
    await runtime.migrate()
    reached = asyncio.Event()
    stopped = asyncio.Event()

    async def work(ctx: Context, state: State) -> dict[str, Any]:
        reached.set()
        try:
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            stopped.set()
            raise
        return {}

    runtime.register(one_node("taken", work))
    started = await runtime.start("taken", {}, scope=SCOPE)
    driving = asyncio.create_task(runtime.drive(started.run_id))
    await asyncio.wait_for(reached.wait(), timeout=5)
    await db.execute("UPDATE hg_runs SET lease_owner = 'other', lease_token = lease_token + 1")

    record = await asyncio.wait_for(driving, timeout=5)

    assert stopped.is_set()
    assert record.status is RunStatus.RUNNING  # with the other worker
