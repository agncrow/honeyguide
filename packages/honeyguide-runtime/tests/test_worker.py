"""Workers: what the heartbeat decides about the runs a worker executes."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
from pydantic import BaseModel

from honeyguide.core import END, START, Context, Graph, RunStatus, Scope
from honeyguide.core.clock import FakeClock
from honeyguide.runtime import Runtime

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

    async def heartbeat_while_a_claim_commits(owner: str, *, lease_seconds: float) -> Any:
        owned = await renew(owner, lease_seconds=lease_seconds)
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
