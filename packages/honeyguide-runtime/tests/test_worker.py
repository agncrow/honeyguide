"""Workers: what the heartbeat decides about the runs a worker executes."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
from pydantic import BaseModel

from honeyguide.core import END, START, Context, Graph, RunStatus, Scope
from honeyguide.core.clock import FakeClock
from honeyguide.core.db import Database
from honeyguide.runtime import Runtime, RuntimeSettings
from honeyguide.runtime.worker import expired_check_interval

SCOPE = Scope.system("t")


class State(BaseModel):
    n: int = 0


@pytest.fixture
def gate() -> asyncio.Event:
    """Runs of the ``gated`` workflow wait for this event, so they stay active in the worker."""
    return asyncio.Event()


@pytest.fixture
async def rt(runtime: Runtime, gate: asyncio.Event) -> Runtime:
    async def wait_for_gate(ctx: Context, state: State) -> dict[str, Any]:
        await gate.wait()
        return {"n": state.n + 1}

    graph = Graph("gated", State)
    graph.add_node("wait_for_gate", wait_for_gate)
    graph.add_edge(START, "wait_for_gate")
    graph.add_edge("wait_for_gate", END)
    runtime.register(graph)
    return runtime


async def wait_for_node(rt: Runtime, run_id: str) -> None:
    """Wait until the run's node has started, so its task is inside the node."""
    for _ in range(500):
        if any(event.type == "node.started" for event in await rt.events(run_id)):
            return
        await asyncio.sleep(0.01)
    raise AssertionError(f"run {run_id} did not reach its node")


async def test_a_run_claimed_while_a_heartbeat_is_in_flight_keeps_running(
    rt: Runtime, gate: asyncio.Event, monkeypatch: pytest.MonkeyPatch
) -> None:
    worker = rt.worker(concurrency=5, run_schedules=False)
    first = await rt.start("gated", {}, scope=SCOPE)
    await worker._claim_more()
    second = await rt.start("gated", {}, scope=SCOPE)
    renew = rt.store.heartbeat

    async def heartbeat_while_a_claim_commits(owner: str, **options: Any) -> Any:
        owned = await renew(owner, **options)
        # The claim commits after the heartbeat read this worker's leases, so the answer
        # does not have the second run, which the worker owns all the same.
        await worker._claim_more()
        return owned

    monkeypatch.setattr(rt.store, "heartbeat", heartbeat_while_a_claim_commits)
    await worker._heartbeat()
    monkeypatch.setattr(rt.store, "heartbeat", renew)

    tasks = [active.task for active in worker._active.values()]
    assert len(tasks) == 2
    gate.set()
    await asyncio.wait_for(asyncio.gather(*tasks, return_exceptions=True), timeout=10)
    assert (await rt.get(first.run_id)).status is RunStatus.COMPLETED
    assert (await rt.get(second.run_id)).status is RunStatus.COMPLETED


async def test_a_run_the_worker_stops_while_it_holds_the_lease_goes_back_to_the_queue(
    rt: Runtime, gate: asyncio.Event
) -> None:
    worker = rt.worker(concurrency=5, run_schedules=False)
    run = await rt.start("gated", {}, scope=SCOPE)
    await worker._claim_more()
    await wait_for_node(rt, run.run_id)
    (active,) = worker._active.values()

    active.task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await active.task

    assert (await rt.get(run.run_id)).status is RunStatus.QUEUED
    gate.set()
    assert (await rt.drive(run.run_id)).status is RunStatus.COMPLETED


async def test_a_run_another_worker_took_over_is_stopped_and_left_to_that_worker(
    rt: Runtime, gate: asyncio.Event, fake_clock: FakeClock
) -> None:
    worker = rt.worker(concurrency=5, run_schedules=False)
    run = await rt.start("gated", {}, scope=SCOPE)
    await worker._claim_more()
    await wait_for_node(rt, run.run_id)
    (active,) = worker._active.values()
    fake_clock.advance(rt.settings.lease_seconds + 1)
    (taken,) = await rt.store.claim("other-worker", limit=1, lease_seconds=30)
    assert taken.run_id == run.run_id

    await worker._heartbeat()

    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(active.task, timeout=5)
    stored = await rt.store.get_run(run.run_id)
    assert stored.record.status is RunStatus.RUNNING
    assert (stored.lease_owner, stored.lease_token) == ("other-worker", taken.token)


async def test_a_run_cancelled_while_its_lease_had_run_out_is_stopped(
    rt: Runtime, gate: asyncio.Event, fake_clock: FakeClock
) -> None:
    worker = rt.worker(concurrency=5, run_schedules=False)
    run = await rt.start("gated", {}, scope=SCOPE)
    await worker._claim_more()
    await wait_for_node(rt, run.run_id)
    (active,) = worker._active.values()
    fake_clock.advance(rt.settings.lease_seconds + 1)
    await rt.cancel(run.run_id)  # nobody seems to execute it, so this ends it at once
    assert (await rt.get(run.run_id)).status is RunStatus.CANCELLED

    await worker._heartbeat()
    await worker._heartbeat()

    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(active.task, timeout=5)


async def test_a_worker_does_not_claim_a_run_that_it_is_executing(
    rt: Runtime, gate: asyncio.Event, fake_clock: FakeClock
) -> None:
    """After an outage longer than a lease the runs of a worker look like those of a dead one.
    The worker claimed them again itself, and began each of them a second time."""
    worker = rt.worker(concurrency=5, run_schedules=False)
    run = await rt.start("gated", {}, scope=SCOPE)
    await worker._claim_more()
    await wait_for_node(rt, run.run_id)
    (active,) = worker._active.values()
    fake_clock.advance(rt.settings.lease_seconds + 1)

    assert await worker._claim_more() == 0

    await worker._heartbeat()
    assert await rt.store.claim("other-worker", limit=1, lease_seconds=30) == []
    gate.set()
    await asyncio.wait_for(active.task, timeout=5)
    record = await rt.get(run.run_id)
    assert (record.status, record.attempts) == (RunStatus.COMPLETED, 1)


def napping(gate: asyncio.Event) -> Graph[State]:
    async def nap(ctx: Context, state: State) -> dict[str, Any]:
        await ctx.sleep(60)
        await gate.wait()
        return {"n": state.n + 1}

    graph = Graph("napping", State)
    graph.add_node("nap", nap)
    graph.add_edge(START, "nap")
    graph.add_edge("nap", END)
    return graph


@pytest.mark.parametrize(("write", "status"), [("finish", "completed"), ("park", "waiting")])
async def test_a_run_that_ends_or_parks_during_a_heartbeat_is_not_reported_as_lost(
    rt: Runtime,
    gate: asyncio.Event,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    write: str,
    status: str,
) -> None:
    """The run is no longer leased while its task is about to say how it went. The worker warned
    that it had lost the lease, for up to a third of its runs."""
    gate.set()
    rt.register(napping(gate))
    committed, answered = asyncio.Event(), asyncio.Event()
    original = getattr(rt.store, write)

    async def slow_answer(*args: Any, **options: Any) -> None:
        await original(*args, **options)
        committed.set()
        await answered.wait()

    monkeypatch.setattr(rt.store, write, slow_answer)
    worker = rt.worker(run_schedules=False)
    await rt.start("gated" if write == "finish" else "napping", {}, scope=SCOPE)
    await worker._claim_more()
    (active,) = worker._active.values()
    await asyncio.wait_for(committed.wait(), timeout=5)

    await worker._heartbeat()

    answered.set()
    assert (await asyncio.wait_for(active.task, timeout=5)).status == status
    assert "lost the lease" not in caplog.text


async def test_a_run_claimed_again_while_its_last_execution_ends_stays_known(
    rt: Runtime, gate: asyncio.Event, fake_clock: FakeClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The end of the first execution made the worker forget the second one, which then
    neither kept its lease nor heard that it was cancelled."""
    rt.register(napping(gate))
    worker = rt.worker(run_schedules=False)
    run = await rt.start("napping", {}, scope=SCOPE)
    park = rt.store.park

    async def park_and_claim(*args: Any, **options: Any) -> None:
        await park(*args, **options)
        fake_clock.advance(61)
        assert await worker._claim_more() == 1

    monkeypatch.setattr(rt.store, "park", park_and_claim)
    await worker._claim_more()
    (first,) = worker._active.values()
    assert (await asyncio.wait_for(first.task, timeout=5)).status == "waiting"

    assert worker.active_runs == [run.run_id]
    (second,) = worker._active.values()
    await rt.cancel(run.run_id)
    await worker._heartbeat()
    assert second.control.cancel_requested
    gate.set()
    await asyncio.wait_for(second.task, timeout=5)
    assert worker.active_runs == []


async def test_a_run_driven_here_goes_on_when_the_heartbeat_meets_its_park(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = FakeClock()
    rt = Runtime(db, clock=clock, settings=RuntimeSettings(heartbeat_seconds=0.01, lease_seconds=30))
    await rt.migrate()
    gate = asyncio.Event()
    gate.set()
    rt.register(napping(gate))
    park = rt.store.park

    async def park_and_beat(*args: Any, **options: Any) -> None:
        await park(*args, **options)
        clock.advance(61)  # the run is due at once
        await asyncio.sleep(5)  # until the heartbeat finds that the run is not leased any more

    monkeypatch.setattr(rt.store, "park", park_and_beat)

    record = await asyncio.wait_for(rt.run("napping", {}, scope=SCOPE), timeout=4)

    assert (record.status, record.state) == (RunStatus.COMPLETED, {"n": 1})


async def test_a_run_made_in_this_process_is_not_taken_by_a_worker(
    rt: Runtime, gate: asyncio.Event, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A worker on the same database could claim the run between its creation and its
    execution, and run() then returned a run that had not ended."""
    gate.set()
    create = rt.store.create_run
    taken: list[Any] = []

    async def create_while_a_worker_looks(**options: Any) -> Any:
        created = await create(**options)
        taken.extend(await rt.store.claim("worker", limit=5, lease_seconds=30))
        return created

    monkeypatch.setattr(rt.store, "create_run", create_while_a_worker_looks)

    record = await rt.run("gated", {"n": 1}, scope=SCOPE)

    assert record.status is RunStatus.COMPLETED and record.state == {"n": 2}
    assert taken == []
    assert record.attempts == 1 and record.started_at is not None
    # A run that exists already, and one that starts later, are driven as before.
    again = await rt.run("gated", {"n": 1}, scope=SCOPE, idempotency_key="k")
    assert (await rt.run("gated", {"n": 5}, scope=SCOPE, idempotency_key="k")).run_id == again.run_id
    later = await rt.run("gated", {}, scope=SCOPE, start_at=rt.clock.now() + 60)
    assert later.status is RunStatus.QUEUED


async def test_a_worker_claims_at_most_one_batch_at_a_time(
    rt: Runtime, gate: asyncio.Event, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Runs that become runnable together are claimed a few at a time, so that several
    workers share them instead of one worker starting all of them at once."""
    runs = [await rt.start("gated", {}, scope=SCOPE) for _ in range(5)]
    limits: list[int] = []
    claim = rt.store.claim

    async def recording_claim(owner: str, *, limit: int, **options: Any) -> Any:
        limits.append(limit)
        return await claim(owner, limit=limit, **options)

    monkeypatch.setattr(rt.store, "claim", recording_claim)
    worker = rt.worker(concurrency=10, poll_interval=0.01, claim_batch=2, run_schedules=False)
    task = asyncio.create_task(worker.run(grace_seconds=1))
    for _ in range(500):
        if len(worker.active_runs) == 5:
            break
        await asyncio.sleep(0.01)
    assert len(worker.active_runs) == 5
    gate.set()
    for _ in range(500):
        statuses = [(await rt.get(run.run_id)).status for run in runs]
        if statuses == [RunStatus.COMPLETED] * 5:
            break
        await asyncio.sleep(0.01)
    worker.request_stop()
    await asyncio.wait_for(task, timeout=5)

    assert max(limits) == 2
    assert worker.executed == 5
    with pytest.raises(ValueError, match="claim_batch"):
        rt.worker(claim_batch=0)


async def test_the_runs_of_a_dead_worker_are_taken_over_batch_after_batch(
    rt: Runtime, gate: asyncio.Event, fake_clock: FakeClock
) -> None:
    """A worker looks for the runs of dead workers once a second, and keeps taking them
    while it finds full batches, instead of taking one batch a second."""
    runs = [await rt.start("gated", {}, scope=SCOPE) for _ in range(5)]
    assert len(await rt.store.claim("dead-worker", limit=5, lease_seconds=30)) == 5
    fake_clock.advance(31)
    worker = rt.worker(concurrency=10, claim_batch=2, run_schedules=False)

    claimed = [await worker._claim_more(worker.claim_batch) for _ in range(4)]

    assert claimed == [2, 2, 1, 0]
    gate.set()
    tasks = [active.task for active in worker._active.values()]
    await asyncio.wait_for(asyncio.gather(*tasks, return_exceptions=True), timeout=10)
    assert [(await rt.get(run.run_id)).status for run in runs] == [RunStatus.COMPLETED] * 5


async def test_a_worker_looks_for_the_runs_of_dead_workers_only_now_and_then(
    rt: Runtime, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Finding the runs of dead workers reads every running run, so a worker does it every
    few seconds, not at every look at the queue."""
    looks: list[bool] = []
    claim = rt.store.claim

    async def recording_claim(owner: str, *, include_expired: bool, **options: Any) -> Any:
        looks.append(include_expired)
        return await claim(owner, include_expired=include_expired, **options)

    monkeypatch.setattr(rt.store, "claim", recording_claim)
    worker = rt.worker(concurrency=10, claim_batch=2, run_schedules=False)
    for _ in range(3):
        await worker._claim_more(worker.claim_batch)

    assert looks == [True, False, False]
    assert expired_check_interval(rt.settings.lease_seconds) == 5.0
    assert expired_check_interval(3.0) == 1.0
