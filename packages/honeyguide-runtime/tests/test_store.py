"""The run store: claiming, fairness across tenants, leases and fencing."""

from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest
from pydantic import BaseModel

from honeyguide.core import END, START, Context, Graph, RunStatus, Scope
from honeyguide.core.budget import BudgetUsage
from honeyguide.core.clock import FakeClock
from honeyguide.core.errors import ConfigurationError, LeaseLostError, ValidationFailedError
from honeyguide.core.journal import JournalEvent
from honeyguide.runtime import NewEvent, Runtime
from honeyguide.runtime.store import Lease, RunStore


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


@pytest.mark.parametrize(
    ("options", "said"),
    [
        ({"priority": 2**31}, "32 bits"),
        ({"priority": -(2**31) - 1}, "32 bits"),
        ({"start_at": float("nan")}, "start_at"),
        ({"start_at": float("inf")}, "start_at"),
    ],
)
async def test_a_run_that_could_never_start_is_refused(
    rt: Runtime, options: dict[str, Any], said: str
) -> None:
    with pytest.raises(ValidationFailedError, match=said):
        await rt.start("noop", {}, scope=Scope.system("t"), **options)
    assert await rt.list_runs(scope=Scope.system("t")) == []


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


async def test_a_lease_says_whether_the_run_was_at_work_somewhere_else(
    rt: Runtime, fake_clock: FakeClock
) -> None:
    new, handed_back, parked, died = [
        (await rt.start("noop", {}, scope=Scope.system("t"))).run_id for _ in range(4)
    ]
    leases = {}
    for run_id in (handed_back, parked, died):
        lease = await rt.store.claim_run(run_id, "w1", lease_seconds=30)
        assert lease is not None and not lease.taken_over
        leases[run_id] = lease
    await rt.store.release(leases[handed_back])
    await rt.store.park(
        leases[parked],
        wake_at=fake_clock.now() + 5,
        waiting_on=[],
        usage=BudgetUsage(),
        reason="a timer",
    )
    fake_clock.advance(31)

    async def claimed_by(owner: str) -> dict[str, bool]:
        claimed = await rt.store.claim(owner, limit=10, lease_seconds=30)
        return {lease.run_id: lease.taken_over for lease in claimed}

    assert await claimed_by("w2") == {new: False, handed_back: False, parked: False, died: True}
    assert await claimed_by("w3") == {}
    fake_clock.advance(31)
    again = await rt.store.claim_run(died, "w3", lease_seconds=30)
    assert again is not None and again.taken_over
    assert await rt.store.claim_run(died, "w4", lease_seconds=30) is None
    assert await claimed_by("w4") == dict.fromkeys((new, handed_back, parked), True)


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


async def claimed(rt: Runtime, count: int, owner: str = "w1") -> list[Lease]:
    leases = []
    for _ in range(count):
        record = await rt.start("noop", {}, scope=Scope.system("t"))
        lease = await rt.store.claim_run(record.run_id, owner, lease_seconds=30)
        assert lease is not None
        leases.append(lease)
    return leases


async def test_appends_of_many_runs_share_round_trips_and_keep_their_order(
    rt: Runtime, monkeypatch: pytest.MonkeyPatch
) -> None:
    leases = await claimed(rt, 6)
    batches: list[int] = []
    fetch_many = rt.store.db.fetch_many

    async def counting(sql: str, params: Any) -> Any:
        batches.append(len(params))
        return await fetch_many(sql, params)

    monkeypatch.setattr(rt.store.db, "fetch_many", counting)

    async def write(lease: Lease) -> list[JournalEvent]:
        return [await rt.store.append(lease, NewEvent("custom", None, {"n": n})) for n in range(3)]

    written = await asyncio.gather(*(write(lease) for lease in leases))

    for lease, events in zip(leases, written, strict=True):
        journal = await rt.store.load_events(lease.run_id)
        custom = [event for event in journal if event.type == "custom"]
        assert [event.seq for event in custom] == [event.seq for event in events]
        assert [event.payload for event in custom] == [{"n": 0}, {"n": 1}, {"n": 2}]
        assert [event.seq for event in journal] == list(range(1, len(journal) + 1))
    if rt.store.db.dialect == "postgres":
        assert sum(batches) == 18
        assert len(batches) < 18  # runs waiting at the same moment shared a statement
    else:
        assert batches == []  # SQLite has one writer: nothing to share


async def test_a_batch_refuses_only_the_write_whose_lease_is_gone(rt: Runtime, fake_clock: FakeClock) -> None:
    kept, lost = await claimed(rt, 2)
    fake_clock.advance(31)
    assert await rt.store.claim_run(lost.run_id, "w2", lease_seconds=30) is not None

    results = await asyncio.gather(
        rt.store.append(kept, NewEvent("custom", None, {})),
        rt.store.append(lost, NewEvent("custom", None, {})),
        return_exceptions=True,
    )

    assert isinstance(results[0], JournalEvent)
    assert isinstance(results[1], LeaseLostError)


async def test_a_value_the_database_refuses_fails_only_its_own_write(
    rt: Runtime, monkeypatch: pytest.MonkeyPatch
) -> None:
    if rt.store.db.dialect != "postgres":
        pytest.skip("only Postgres refuses a NUL character in JSON")
    good, bad = await claimed(rt, 2)
    # to_json replaces the characters that Postgres refuses. Without it one gets through.
    monkeypatch.setattr("honeyguide.runtime.store.to_json", json.dumps)

    results = await asyncio.gather(
        rt.store.append(good, NewEvent("custom", None, {"text": "fine"})),
        rt.store.append(bad, NewEvent("custom", None, {"text": "nul \x00"})),
        return_exceptions=True,
    )

    assert isinstance(results[0], JournalEvent)
    assert isinstance(results[1], Exception) and getattr(results[1], "sqlstate", "").startswith("22")
    assert [event.type for event in await rt.store.load_events(bad.run_id)] == ["run.created"]


async def test_a_cancelled_write_that_was_still_waiting_is_not_made(
    rt: Runtime, monkeypatch: pytest.MonkeyPatch
) -> None:
    if rt.store.db.dialect != "postgres":
        pytest.skip("only Postgres batches writes")
    first, second = await claimed(rt, 2)
    release = asyncio.Event()
    fetch_many = rt.store.db.fetch_many

    async def held(sql: str, params: Any) -> Any:
        await release.wait()
        return await fetch_many(sql, params)

    monkeypatch.setattr(rt.store.db, "fetch_many", held)
    in_flight = asyncio.create_task(rt.store.append(first, NewEvent("custom", None, {})))
    await asyncio.sleep(0.01)  # the first write is in flight; the second one waits behind it
    waiting = asyncio.create_task(rt.store.append(second, NewEvent("custom", None, {})))
    await asyncio.sleep(0.01)
    waiting.cancel()
    release.set()

    assert (await in_flight).type == "custom"
    with pytest.raises(asyncio.CancelledError):
        await waiting
    await asyncio.sleep(0.01)
    assert [event.type for event in await rt.store.load_events(second.run_id)] == ["run.created"]


async def test_checkpoints_committed_together_record_their_own_events(rt: Runtime) -> None:
    from honeyguide.runtime.store import Checkpoint

    leases = await claimed(rt, 4)

    async def commit(lease: Lease, n: int) -> Checkpoint:
        checkpoint = Checkpoint(superstep=1, state={"n": n})
        return await rt.store.commit_checkpoint(lease, checkpoint, NewEvent("superstep.committed", None, {}))

    committed = await asyncio.gather(*(commit(lease, n) for n, lease in enumerate(leases)))

    for n, (lease, checkpoint) in enumerate(zip(leases, committed, strict=True)):
        stored = await rt.store.get_run(lease.run_id)
        assert stored.checkpoint.seq == checkpoint.seq
        assert stored.checkpoint.state == {"n": n}
        journal = await rt.store.load_events(lease.run_id)
        assert journal[-1].type == "superstep.committed" and journal[-1].seq == checkpoint.seq


async def test_writes_go_one_by_one_when_batching_is_off(rt: Runtime) -> None:
    (lease,) = await claimed(rt, 1)
    store = RunStore(rt.store.db, rt.clock, batch_writes=False)

    event = await store.append(lease, NewEvent("custom", None, {"n": 1}))

    assert event.seq == 2
    assert (await store.load_events(lease.run_id))[-1].payload == {"n": 1}


# -- cancelling a run that is about to wait -----------------------------------------------------


async def test_a_run_asked_to_stop_while_it_executes_does_not_wait_first(rt: Runtime) -> None:
    """The request came after the last look at it and before the run parked. The run then
    waited for its signal, perhaps for ever, with the request on its row."""
    (lease,) = await claimed(rt, 1)
    assert await rt.cancel(lease.run_id)

    await rt.store.park(lease, wake_at=None, waiting_on=["never"], usage=BudgetUsage(), reason="")

    assert (await rt.get(lease.run_id)).status is RunStatus.QUEUED
    assert await rt.drain() == 1
    assert (await rt.get(lease.run_id)).status is RunStatus.CANCELLED


async def test_a_cancel_request_and_a_run_that_parks_at_the_same_moment(rt: Runtime) -> None:
    """Whichever of the two comes first, the run ends as cancelled."""
    for lease in await claimed(rt, 12):
        parking = rt.store.park(
            lease, wake_at=None, waiting_on=["never"], usage=BudgetUsage(), reason="signal never"
        )
        _, accepted = await asyncio.gather(parking, rt.cancel(lease.run_id))
        assert accepted
        await rt.drain()
        record = await rt.get(lease.run_id)
        assert record.status is RunStatus.CANCELLED
        events = [event.type for event in await rt.events(lease.run_id)]
        assert events.count("run.cancelled") == 1


async def test_a_run_whose_worker_died_is_cancelled_at_once(rt: Runtime, fake_clock: FakeClock) -> None:
    (lease,) = await claimed(rt, 1)
    fake_clock.advance(31)

    assert await rt.cancel(lease.run_id)

    assert (await rt.get(lease.run_id)).status is RunStatus.CANCELLED
    with pytest.raises(LeaseLostError):
        await rt.store.append(lease, NewEvent("custom", None, {}))


# -- signals ------------------------------------------------------------------------------------


async def test_one_signal_is_never_given_to_two_waits(rt: Runtime) -> None:
    record = await rt.start("noop", {}, scope=Scope.system("t"))
    for n in range(10):
        await rt.signal(record.run_id, "tick", n)

    taken = await asyncio.gather(*(rt.store.take_signal(record.run_id, "tick") for _ in range(16)))

    # A wait that finds the oldest signal in use may come away empty. It asks again.
    payloads = [payload for found, payload in taken if found]
    while (more := await rt.store.take_signal(record.run_id, "tick"))[0]:
        payloads.append(more[1])
    assert sorted(payloads) == list(range(10))


async def test_a_signal_delivered_twice_at_the_same_moment_is_stored_once(rt: Runtime) -> None:
    record = await rt.start("noop", {}, scope=Scope.system("t"))

    results = await asyncio.gather(
        *(rt.signal(record.run_id, "paid", {"n": n}, dedupe_key="invoice-7") for n in range(8))
    )

    assert sorted(results) == [False] * 7 + [True]
    assert (await rt.store.take_signal(record.run_id, "paid"))[0]
    assert await rt.store.take_signal(record.run_id, "paid") == (False, None)


# -- limits and claims --------------------------------------------------------------------------


async def test_tenant_limits_that_cannot_work_are_refused(rt: Runtime) -> None:
    for weight in (0.0, -1.0, float("nan"), float("inf")):
        with pytest.raises(ConfigurationError, match="weight of a tenant"):
            await rt.set_tenant_limits("t", weight=weight)
    with pytest.raises(ConfigurationError, match="max_concurrency"):
        await rt.set_tenant_limits("t", max_concurrency=-1)


async def test_a_weight_of_zero_in_the_table_does_not_stop_the_queue(rt: Runtime) -> None:
    """Older versions stored it. Dividing by it stopped every worker on Postgres."""
    await rt.set_tenant_limits("free", max_concurrency=5)
    await rt.store.db.execute("UPDATE hg_tenant_limits SET weight = 0")
    for tenant in ("free", "paying"):
        await rt.start("noop", {}, scope=Scope.system(tenant))

    leases = await rt.store.claim("w1", limit=5, lease_seconds=30)

    assert len(leases) == 2
