"""The run store: claiming, fairness across tenants, leases and fencing."""

from __future__ import annotations

from typing import Any

import pytest
from pydantic import BaseModel

from honeyguide.core import END, START, Context, Graph, RunStatus, Scope
from honeyguide.core.clock import FakeClock
from honeyguide.core.errors import LeaseLostError
from honeyguide.runtime import NewEvent, Runtime


class State(BaseModel):
    n: int = 0


async def noop(ctx: Context, state: State) -> dict[str, Any]:
    return {"n": state.n + 1}


@pytest.fixture
async def rt(runtime: Runtime) -> Runtime:
    graph = Graph("noop", State)
    graph.add_node("noop", noop)
    graph.add_edge(START, "noop")
    graph.add_edge("noop", END)
    runtime.register(graph)
    return runtime


async def tenant_of(rt: Runtime, run_id: str) -> str:
    return (await rt.get(run_id)).tenant_id


async def test_claiming_is_fair_across_tenants(rt: Runtime) -> None:
    for _ in range(10):
        await rt.start("noop", {}, scope=Scope.system("bulk"))
    for _ in range(2):
        await rt.start("noop", {}, scope=Scope.system("interactive"))

    leases = await rt.store.claim("w1", limit=4, lease_seconds=30)

    tenants = [await tenant_of(rt, lease.run_id) for lease in leases]
    assert sorted(tenants) == ["bulk", "bulk", "interactive", "interactive"]


async def test_tenant_concurrency_limit_weight_and_pause(rt: Runtime, fake_clock: FakeClock) -> None:
    for _ in range(5):
        await rt.start("noop", {}, scope=Scope.system("capped"))
    for _ in range(5):
        await rt.start("noop", {}, scope=Scope.system("paused"))
    await rt.set_tenant_limits("capped", max_concurrency=2)
    await rt.set_tenant_limits("paused", paused_until=fake_clock.now() + 600)

    first = await rt.store.claim("w1", limit=10, lease_seconds=3600)
    assert [await tenant_of(rt, lease.run_id) for lease in first] == ["capped", "capped"]
    # Two runs of the capped tenant are executing, so it gets no more until one finishes.
    assert await rt.store.claim("w2", limit=10, lease_seconds=30) == []

    fake_clock.advance(601)
    later = await rt.store.claim("w2", limit=3, lease_seconds=60)
    assert {await tenant_of(rt, lease.run_id) for lease in later} == {"paused"}


async def test_priority_orders_runs_within_a_tenant(rt: Runtime) -> None:
    scope = Scope.system("t")
    low = await rt.start("noop", {}, scope=scope, priority=0)
    high = await rt.start("noop", {}, scope=scope, priority=5)

    leases = await rt.store.claim("w1", limit=1, lease_seconds=30)

    assert [lease.run_id for lease in leases] == [high.run_id]
    assert low.run_id != high.run_id


async def test_two_workers_never_claim_the_same_run(rt: Runtime) -> None:
    import asyncio

    for _ in range(20):
        await rt.start("noop", {}, scope=Scope.system("t"))

    batches = await asyncio.gather(*(rt.store.claim(f"w{i}", limit=20, lease_seconds=30) for i in range(4)))

    claimed = [lease.run_id for batch in batches for lease in batch]
    assert len(claimed) == 20
    assert len(set(claimed)) == 20


async def test_a_worker_that_lost_its_lease_cannot_write(rt: Runtime, fake_clock: FakeClock) -> None:
    record = await rt.start("noop", {}, scope=Scope.system("t"))
    old = await rt.store.claim_run(record.run_id, "old-worker", lease_seconds=30)
    assert old is not None

    fake_clock.advance(31)  # the old worker stalled and its lease expired
    new = await rt.store.claim_run(record.run_id, "new-worker", lease_seconds=30)
    assert new is not None and new.token == old.token + 1

    with pytest.raises(LeaseLostError):
        await rt.store.append(old, NewEvent("custom", None, {"name": "late write"}))
    with pytest.raises(LeaseLostError):
        await rt.store.append_many(old, [NewEvent("custom", None, {})])
    assert "old-worker" not in await rt.store.heartbeat("old-worker", lease_seconds=30)

    outcome = await rt.engine.execute(old)
    assert outcome.status == "lost"
    assert (await rt.engine.execute(new)).status == "completed"
    assert (await rt.get(record.run_id)).status is RunStatus.COMPLETED


async def test_delayed_start_is_not_claimed_early(rt: Runtime, fake_clock: FakeClock) -> None:
    record = await rt.start("noop", {}, scope=Scope.system("t"), start_at=fake_clock.now() + 60)

    assert await rt.store.claim("w1", limit=5, lease_seconds=30) == []
    fake_clock.advance(61)
    leases = await rt.store.claim("w1", limit=5, lease_seconds=30)

    assert [lease.run_id for lease in leases] == [record.run_id]


async def test_drain_executes_everything_runnable(rt: Runtime) -> None:
    runs = [await rt.start("noop", {"n": i}, scope=Scope.system(f"t{i % 3}")) for i in range(7)]

    executed = await rt.drain()

    assert executed == 7
    for run in runs:
        assert (await rt.get(run.run_id)).status is RunStatus.COMPLETED


async def test_worker_runs_claimed_work_concurrently_and_stops_cleanly(rt: Runtime) -> None:
    import asyncio

    runs = [await rt.start("noop", {"n": i}, scope=Scope.system("t")) for i in range(6)]
    worker = rt.worker(concurrency=3, poll_interval=0.01, run_schedules=False)

    task = asyncio.create_task(worker.run(grace_seconds=1))
    for _ in range(500):
        statuses = [(await rt.get(run.run_id)).status for run in runs]
        if all(status is RunStatus.COMPLETED for status in statuses):
            break
        await asyncio.sleep(0.01)
    worker.request_stop()
    await asyncio.wait_for(task, timeout=5)

    final = [(await rt.get(run.run_id)).status for run in runs]
    assert final == [RunStatus.COMPLETED] * 6
    assert worker.executed == 6
    assert worker.active_runs == []
