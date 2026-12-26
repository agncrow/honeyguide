"""Timers, signals and cancellation: waiting never holds a worker."""

from __future__ import annotations

import asyncio
from typing import Annotated, Any

import pytest
from pydantic import BaseModel

from honeyguide.core import END, START, Context, Graph, RunStatus, Scope, append, step
from honeyguide.core.clock import FakeClock
from honeyguide.runtime import Runtime
from honeyguide.runtime.context import RunControl

SCOPE = Scope.system("tenant-a")


class State(BaseModel):
    notes: Annotated[list[str], append] = []
    answer: Any = None


def single(name: str, node: Any) -> Graph[State]:
    graph = Graph(name, State)
    graph.add_node("work", node)
    graph.add_edge(START, "work")
    graph.add_edge("work", END)
    return graph


async def test_long_sleep_parks_and_wakes_when_due(runtime: Runtime, fake_clock: FakeClock) -> None:
    executions = {"before": 0}

    @step
    async def before() -> str:
        executions["before"] += 1
        return "before"

    async def work(ctx: Context, state: State) -> dict[str, Any]:
        first = await before(ctx)
        await ctx.sleep(86_400)
        return {"notes": [first, "after"]}

    runtime.register(single("sleeper", work))
    parked = await runtime.run("sleeper", {}, scope=SCOPE)

    assert parked.status is RunStatus.WAITING
    assert parked.wake_at == pytest.approx(fake_clock.now() + 86_400)
    assert (await runtime.drive(parked.run_id)).status is RunStatus.WAITING  # not due yet

    fake_clock.advance(86_401)
    final = await runtime.drive(parked.run_id)

    assert final.status is RunStatus.COMPLETED
    assert final.result is not None and final.result["notes"] == ["before", "after"]
    assert executions["before"] == 1


async def test_short_sleep_is_waited_out_inline(runtime: Runtime) -> None:
    async def work(ctx: Context, state: State) -> dict[str, Any]:
        await ctx.sleep(0.5)
        return {"notes": ["ok"]}

    runtime.register(single("napper", work))
    record = await runtime.run("napper", {}, scope=SCOPE)

    assert record.status is RunStatus.COMPLETED
    assert not (await runtime.trace(record.run_id)).events_of("run.parked")


async def test_signal_wakes_a_waiting_run_with_its_payload(runtime: Runtime) -> None:
    async def work(ctx: Context, state: State) -> dict[str, Any]:
        return {"answer": await ctx.wait_signal("reply")}

    runtime.register(single("waiter", work))
    parked = await runtime.run("waiter", {}, scope=SCOPE)
    assert parked.status is RunStatus.WAITING
    assert parked.waiting_on == ["reply"]

    assert await runtime.signal(parked.run_id, "reply", {"approved": True})
    final = await runtime.drive(parked.run_id)

    assert final.status is RunStatus.COMPLETED
    assert final.result is not None and final.result["answer"] == {"approved": True}


async def test_signal_sent_before_the_wait_is_not_lost(runtime: Runtime) -> None:
    async def work(ctx: Context, state: State) -> dict[str, Any]:
        return {"answer": await ctx.wait_signal("early")}

    runtime.register(single("early", work))
    record = await runtime.start("early", {}, scope=SCOPE)
    await runtime.signal(record.run_id, "early", "hello")

    final = await runtime.drive(record.run_id)

    assert final.status is RunStatus.COMPLETED
    assert final.result is not None and final.result["answer"] == "hello"


async def test_wait_signal_times_out_with_none(runtime: Runtime, fake_clock: FakeClock) -> None:
    async def work(ctx: Context, state: State) -> dict[str, Any]:
        reply = await ctx.wait_signal("reply", timeout=600)
        return {"notes": ["timed out" if reply is None else "got it"]}

    runtime.register(single("timeout", work))
    parked = await runtime.run("timeout", {}, scope=SCOPE)
    assert parked.status is RunStatus.WAITING
    assert parked.wake_at == pytest.approx(fake_clock.now() + 600)

    fake_clock.advance(601)
    final = await runtime.drive(parked.run_id)

    assert final.result is not None and final.result["notes"] == ["timed out"]


async def test_unrelated_signal_does_not_complete_the_wait(runtime: Runtime) -> None:
    async def work(ctx: Context, state: State) -> dict[str, Any]:
        return {"answer": await ctx.wait_signal("wanted")}

    runtime.register(single("picky", work))
    parked = await runtime.run("picky", {}, scope=SCOPE)

    await runtime.signal(parked.run_id, "other", 1)
    still = await runtime.drive(parked.run_id)
    assert still.status is RunStatus.WAITING

    await runtime.signal(parked.run_id, "wanted", 2)
    final = await runtime.drive(parked.run_id)
    assert final.result is not None and final.result["answer"] == 2


async def test_duplicate_signals_are_dropped_by_dedupe_key(runtime: Runtime) -> None:
    async def work(ctx: Context, state: State) -> dict[str, Any]:
        first = await ctx.wait_signal("tick")
        second = await ctx.wait_signal("tick", timeout=1)
        return {"answer": [first, second]}

    runtime.register(single("dedupe", work))
    record = await runtime.start("dedupe", {}, scope=SCOPE)

    assert await runtime.signal(record.run_id, "tick", "a", dedupe_key="webhook-1")
    assert not await runtime.signal(record.run_id, "tick", "a", dedupe_key="webhook-1")
    final = await runtime.drive(record.run_id)

    assert final.status is RunStatus.COMPLETED
    assert final.result is not None and final.result["answer"] == ["a", None]


async def test_cancel_a_parked_run_and_refuse_signals_afterwards(runtime: Runtime) -> None:
    async def work(ctx: Context, state: State) -> dict[str, Any]:
        await ctx.wait_signal("never")
        return {}

    runtime.register(single("cancelme", work))
    parked = await runtime.run("cancelme", {}, scope=SCOPE)

    assert await runtime.cancel(parked.run_id)
    cancelled = await runtime.get(parked.run_id)

    assert cancelled.status is RunStatus.CANCELLED
    assert (await runtime.trace(parked.run_id)).events[-1].type == "run.cancelled"
    assert not await runtime.signal(parked.run_id, "never")
    assert not await runtime.cancel(parked.run_id)
    assert (await runtime.drive(parked.run_id)).status is RunStatus.CANCELLED


async def test_cancel_request_stops_a_run_at_its_next_call(runtime: Runtime) -> None:
    done: list[str] = []
    control = RunControl()

    @step
    async def first() -> str:
        done.append("first")
        return "first"

    @step
    async def second() -> str:
        done.append("second")
        return "second"

    async def work(ctx: Context, state: State) -> dict[str, Any]:
        await first(ctx)
        # The cancel request arrives while the run is executing. The worker's heartbeat
        # sees it and tells the engine, which is what the next two lines stand in for.
        await runtime.cancel(ctx.run_id)
        owned = await runtime.store.heartbeat("worker-1", lease_seconds=30)
        control.cancel_requested = owned[ctx.run_id][1]
        await second(ctx)
        return {}

    runtime.register(single("cancelrun", work))
    record = await runtime.start("cancelrun", {}, scope=SCOPE)
    lease = await runtime.store.claim_run(record.run_id, "worker-1", lease_seconds=30)
    assert lease is not None

    outcome = await runtime.engine.execute(lease, control=control)

    assert outcome.status == "cancelled"
    assert done == ["first"]
    assert (await runtime.get(record.run_id)).status is RunStatus.CANCELLED


async def test_parked_time_does_not_count_as_elapsed(runtime: Runtime, fake_clock: FakeClock) -> None:
    elapsed: list[float] = []

    async def work(ctx: Context, state: State) -> dict[str, Any]:
        await ctx.wait_signal("go")
        elapsed.append(ctx.elapsed())
        return {}

    runtime.register(single("elapsed", work))
    parked = await runtime.run("elapsed", {}, scope=SCOPE)
    fake_clock.advance(7 * 86_400)
    await runtime.signal(parked.run_id, "go")
    final = await runtime.drive(parked.run_id)

    assert final.status is RunStatus.COMPLETED
    assert elapsed[-1] < 1.0


async def test_a_cancel_that_arrives_just_before_a_wait_is_carried_out(runtime: Runtime) -> None:
    reached, go = asyncio.Event(), asyncio.Event()

    async def work(ctx: Context, state: State) -> dict[str, Any]:
        reached.set()
        await go.wait()
        await ctx.wait_signal("never")
        return {}

    runtime.register(single("stuck", work))
    started = await runtime.start("stuck", {}, scope=SCOPE)
    driving = asyncio.create_task(runtime.drive(started.run_id))
    await asyncio.wait_for(reached.wait(), timeout=5)

    assert await runtime.cancel(started.run_id)
    go.set()

    assert (await asyncio.wait_for(driving, timeout=5)).status is RunStatus.CANCELLED


async def test_a_signal_and_other_calls_of_the_run_at_the_same_moment(runtime: Runtime) -> None:
    """Taking a signal held the database and waited for the order of the run's writes, while
    a write that had its turn in that order waited for the database."""

    @step
    async def note(n: int) -> str:
        await asyncio.sleep(0)
        return f"note {n}"

    async def work(ctx: Context, state: State) -> dict[str, Any]:
        await ctx.now()
        results = await asyncio.gather(
            *(ctx.wait_signal(f"s{n}") for n in range(4)), *(note(ctx, n) for n in range(4))
        )
        return {"notes": [str(result) for result in results]}

    runtime.register(single("busy", work))
    for _ in range(5):
        record = await runtime.start("busy", {}, scope=SCOPE)
        for n in range(4):
            await runtime.signal(record.run_id, f"s{n}", n)
        final = await asyncio.wait_for(runtime.drive(record.run_id), timeout=20)
        assert final.status is RunStatus.COMPLETED
        assert final.state["notes"] == ["0", "1", "2", "3", "note 0", "note 1", "note 2", "note 3"]


async def test_a_deferred_event_and_a_signal_do_not_wait_for_each_other(runtime: Runtime) -> None:
    """The same, forced: another write of the run starts while the signal is being taken."""

    async def work(ctx: Context, state: State) -> dict[str, Any]:
        env = ctx._env  # type: ignore[attr-defined]
        taking = asyncio.Event()

        async def write_beside() -> None:
            await taking.wait()
            env.defer("custom", ctx.visit_id, {"name": "beside", "n": 99, "payload": {}})
            await env.flush()

        async def take_slowly(run_id: str, name: str) -> Any:
            taking.set()
            await asyncio.sleep(0.05)
            return await take(run_id, name)

        beside = asyncio.create_task(write_beside())
        await asyncio.sleep(0)
        take, env.store.take_signal = env.store.take_signal, take_slowly
        try:
            answer = await ctx.wait_signal("go")
        finally:
            env.store.take_signal = take
        await beside
        return {"answer": answer}

    runtime.register(single("forced", work))
    record = await runtime.start("forced", {}, scope=SCOPE)
    await runtime.signal(record.run_id, "go", "yes")

    final = await asyncio.wait_for(runtime.drive(record.run_id), timeout=10)

    assert final.status is RunStatus.COMPLETED
    assert final.state["answer"] == "yes"
    assert len((await runtime.trace(record.run_id)).events_of("custom")) == 1


async def test_work_done_from_scratch_receives_its_signals_again(runtime: Runtime) -> None:
    """The signal was marked as used by the attempt that is thrown away, so the run waited
    for a second one that nobody would send."""
    broken = {"on": True}

    async def work(ctx: Context, state: State) -> dict[str, Any]:
        first = await ctx.wait_signal("reply")
        second = await ctx.wait_signal("reply")
        if broken["on"]:
            raise RuntimeError("a bug")
        return {"answer": [first, second]}

    runtime.register(single("again", work))
    record = await runtime.start("again", {}, scope=SCOPE)
    for payload in ("one", "two"):
        await runtime.signal(record.run_id, "reply", payload)
    assert (await runtime.drive(record.run_id)).status is RunStatus.FAILED

    broken["on"] = False
    assert await runtime.retry(record.run_id, discard_in_flight=True)
    final = await runtime.drive(record.run_id)

    assert final.status is RunStatus.COMPLETED
    assert final.state["answer"] == ["one", "two"]
