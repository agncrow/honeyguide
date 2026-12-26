"""Runs that take their workers down: how often they are tried again, and when."""

from __future__ import annotations

import asyncio
import operator
from collections.abc import Callable
from typing import Annotated, Any

import pytest
from pydantic import BaseModel, Field

from honeyguide.core import END, START, CallFailedError, Context, Graph, RunRecord, RunStatus, Scope, step
from honeyguide.core.clock import FakeClock
from honeyguide.core.db import Database
from honeyguide.core.testing import SimulatedCrash
from honeyguide.runtime import Runtime, RuntimeSettings
from honeyguide.runtime.engine import hold_back_seconds

SCOPE = Scope.system("t")


class State(BaseModel):
    notes: Annotated[list[str], operator.add] = Field(default_factory=list)


def one_node(node: Any, name: str = "loop") -> Graph[State]:
    graph = Graph(name, State)
    graph.add_node("work", node)
    graph.add_edge(START, "work")
    graph.add_edge("work", END)
    return graph


async def next_worker(runtime: Runtime, run_id: str) -> RunRecord:
    """What the next worker does with the run, once the lease of the one before has run out."""
    clock = runtime.clock
    assert isinstance(clock, FakeClock)
    clock.advance(runtime.settings.lease_seconds + 1)
    return await runtime.drive(run_id)


async def die(runtime: Runtime, run_id: str, times: int) -> None:
    for _ in range(times):
        with pytest.raises(SimulatedCrash):
            await next_worker(runtime, run_id)


async def takeovers(runtime: Runtime, run_id: str) -> list[int]:
    started = (await runtime.trace(run_id)).events_of("run.started")
    return [event.payload["takeovers"] for event in started if "takeovers" in event.payload]


async def test_a_node_that_keeps_killing_its_worker_fails_the_run(runtime: Runtime) -> None:
    lives: list[int] = []

    async def work(ctx: Context, state: State) -> dict[str, Any]:
        lives.append(1)
        raise SimulatedCrash("the node's own code")

    runtime.register(one_node(work))
    run = await runtime.start("loop", {}, scope=SCOPE)
    await die(runtime, run.run_id, 5)
    final = await next_worker(runtime, run.run_id)

    assert final.status is RunStatus.FAILED
    assert len(lives) == 5
    assert await takeovers(runtime, run.run_id) == [1, 2, 3, 4, 5]
    assert final.error is not None
    assert (final.error["type"], final.error["node"]) == ("WorkerCrashLoop", "work")
    assert final.error["message"].startswith("5 workers in a row stopped while they executed 'work'")
    (failed,) = (await runtime.trace(run.run_id)).events_of("run.failed")
    assert failed.payload["error"] == final.error


async def test_a_retry_after_that_starts_to_count_again(runtime: Runtime) -> None:
    lives: list[int] = []

    async def work(ctx: Context, state: State) -> dict[str, Any]:
        lives.append(1)
        if len(lives) < 10:
            raise SimulatedCrash("the node's own code")
        return {"notes": ["repaired"]}

    runtime.register(one_node(work))
    run = await runtime.start("loop", {}, scope=SCOPE)
    await die(runtime, run.run_id, 5)
    assert (await next_worker(runtime, run.run_id)).status is RunStatus.FAILED

    assert await runtime.retry(run.run_id)
    await die(runtime, run.run_id, 4)
    final = await next_worker(runtime, run.run_id)

    assert final.status is RunStatus.COMPLETED
    assert final.state == {"notes": ["repaired"]}


async def test_a_run_that_gets_further_each_time_goes_on(runtime: Runtime) -> None:
    died_after: list[int] = []

    @step
    async def note(n: int) -> str:
        return f"part {n}"

    async def work(ctx: Context, state: State) -> dict[str, Any]:
        notes = []
        for n in range(8):
            notes.append(await note(ctx, n))
            if n == len(died_after):
                died_after.append(n)
                raise SimulatedCrash("between two steps")
        return {"notes": notes}

    runtime.register(one_node(work))
    run = await runtime.start("loop", {}, scope=SCOPE)
    await die(runtime, run.run_id, 8)
    final = await next_worker(runtime, run.run_id)

    assert final.status is RunStatus.COMPLETED
    assert len(final.state["notes"]) == 8
    assert await takeovers(runtime, run.run_id) == [1] * 8


async def test_a_run_that_waits_in_between_starts_to_count_again(runtime: Runtime) -> None:
    async def work(ctx: Context, state: State) -> dict[str, Any]:
        for n in range(3):
            await ctx.wait_signal(f"go-{n}")
            deaths[n] += 1
            if deaths[n] < 5:
                raise SimulatedCrash("after a wait")
        return {"notes": ["done"]}

    deaths = [0, 0, 0]
    runtime.register(one_node(work))
    run = await runtime.start("loop", {}, scope=SCOPE)
    for n in range(3):
        assert (await runtime.drive(run.run_id)).status is RunStatus.WAITING
        await runtime.signal(run.run_id, f"go-{n}")
        with pytest.raises(SimulatedCrash):
            await runtime.drive(run.run_id)
        await die(runtime, run.run_id, 3)
        last = await next_worker(runtime, run.run_id)

    assert last.status is RunStatus.COMPLETED
    assert await takeovers(runtime, run.run_id) == [1, 2, 3, 4] * 3


async def test_a_call_has_its_own_limit_and_the_node_decides_what_comes_then(
    db: Database, fake_clock: FakeClock
) -> None:
    settings = RuntimeSettings(max_run_restarts=2, max_call_restarts=4)
    runtime = Runtime(db, clock=fake_clock, settings=settings)
    await runtime.migrate()
    made: list[int] = []

    @step
    async def poison() -> str:
        made.append(1)
        raise SimulatedCrash("in a step")

    async def work(ctx: Context, state: State) -> dict[str, Any]:
        try:
            return {"notes": [await poison(ctx)]}
        except CallFailedError as exc:
            return {"notes": [exc.error_type]}

    runtime.register(one_node(work))
    run = await runtime.start("loop", {}, scope=SCOPE)
    await die(runtime, run.run_id, 4)
    final = await next_worker(runtime, run.run_id)

    assert final.status is RunStatus.COMPLETED
    assert final.state == {"notes": ["WorkerCrashLoop"]}
    assert len(made) == 4


async def test_a_call_in_flight_that_is_never_reached_again_does_not_keep_the_run_going(
    runtime: Runtime,
) -> None:
    made: list[int] = []

    @step
    async def slow() -> str:
        made.append(1)
        raise SimulatedCrash("in a step")

    async def work(ctx: Context, state: State) -> dict[str, Any]:
        if made:
            raise SimulatedCrash("before the step is made again")
        return {"notes": [await slow(ctx)]}

    runtime.register(one_node(work))
    run = await runtime.start("loop", {}, scope=SCOPE)
    await die(runtime, run.run_id, 6)  # one more than the call would have been given
    final = await next_worker(runtime, run.run_id)

    assert final.status is RunStatus.FAILED
    assert final.error is not None and final.error["type"] == "WorkerCrashLoop"
    assert len(made) == 1


async def test_a_router_that_kills_its_worker_fails_the_run(runtime: Runtime) -> None:
    visits: list[int] = []

    async def work(ctx: Context, state: State) -> dict[str, Any]:
        visits.append(1)
        return {"notes": ["worked"]}

    def route(state: State) -> str:
        raise SimulatedCrash("in a router")

    graph = Graph("loop", State)
    graph.add_node("work", work)
    graph.add_edge(START, "work")
    graph.add_conditional_edges("work", route, [END])
    runtime.register(graph)
    run = await runtime.start("loop", {}, scope=SCOPE)
    await die(runtime, run.run_id, 5)
    final = await next_worker(runtime, run.run_id)

    assert final.status is RunStatus.FAILED
    assert final.error is not None
    assert final.error["message"].startswith("5 workers in a row stopped after 'work' had finished")
    assert len(visits) == 1


async def test_a_run_that_its_worker_hands_back_is_not_counted(runtime: Runtime) -> None:
    """A worker that is told to stop gives its runs back. That says nothing against them."""
    entered = asyncio.Event()
    stops: list[int] = []

    async def work(ctx: Context, state: State) -> dict[str, Any]:
        if len(stops) < 8:
            entered.set()
            await asyncio.sleep(3600)
        return {"notes": ["done"]}

    runtime.register(one_node(work))
    run = await runtime.start("loop", {}, scope=SCOPE)
    for _ in range(8):
        worker = runtime.worker(run_schedules=False, poll_interval=0.01)
        serving = asyncio.create_task(worker.run(grace_seconds=0))
        await asyncio.wait_for(entered.wait(), 10)
        entered.clear()
        stops.append(1)
        worker.request_stop()
        await asyncio.wait_for(serving, 10)

    final = await runtime.drive(run.run_id)
    assert final.status is RunStatus.COMPLETED
    assert await takeovers(runtime, run.run_id) == []


async def test_a_run_that_was_only_claimed_when_its_worker_died_is_not_counted(runtime: Runtime) -> None:
    """The worker died, of something else, before it came to execute the run."""
    lives: list[int] = []

    async def work(ctx: Context, state: State) -> dict[str, Any]:
        lives.append(1)
        if len(lives) < 5:
            raise SimulatedCrash("the node's own code")
        return {"notes": ["done"]}

    runtime.register(one_node(work))
    run = await runtime.start("loop", {}, scope=SCOPE)
    await die(runtime, run.run_id, 3)
    assert isinstance(runtime.clock, FakeClock)
    for n in range(4):
        runtime.clock.advance(runtime.settings.lease_seconds + 1)
        assert await runtime.store.claim_run(run.run_id, f"dies at once {n}", lease_seconds=30)
    await die(runtime, run.run_id, 1)
    final = await next_worker(runtime, run.run_id)

    assert final.status is RunStatus.COMPLETED
    assert await takeovers(runtime, run.run_id) == [1, 2, 2, 3]


async def test_a_run_that_somebody_cancelled_is_cancelled_and_does_not_fail(runtime: Runtime) -> None:
    async def work(ctx: Context, state: State) -> dict[str, Any]:
        raise SimulatedCrash("the node's own code")

    runtime.register(one_node(work))
    run = await runtime.start("loop", {}, scope=SCOPE)
    await die(runtime, run.run_id, 4)
    assert isinstance(runtime.clock, FakeClock)
    runtime.clock.advance(runtime.settings.lease_seconds + 1)
    assert await runtime.store.claim_run(run.run_id, "the fifth", lease_seconds=30)
    assert await runtime.cancel(run.run_id)

    assert (await next_worker(runtime, run.run_id)).status is RunStatus.CANCELLED


async def test_a_worker_lets_the_run_wait_longer_each_time(runtime: Runtime, fake_clock: FakeClock) -> None:
    lives: list[int] = []

    async def work(ctx: Context, state: State) -> dict[str, Any]:
        lives.append(1)
        raise SimulatedCrash("the node's own code")

    runtime.register(one_node(work))
    run = await runtime.start("loop", {}, scope=SCOPE)
    lease = runtime.settings.lease_seconds

    async def look() -> int:
        """What a new worker finds to do, the runs of dead workers included."""
        return int(await runtime.worker(run_schedules=False).run_once())

    assert await look() == 1  # dies
    fake_clock.advance(lease + 1)
    assert await look() == 1  # taken over at once, dies
    delays = []
    for _ in range(3):
        before = len(lives)
        fake_clock.advance(lease + 1)
        assert await look() == 1  # taken over, and not executed yet
        assert len(lives) == before
        held = await runtime.get(run.run_id)
        assert held.status is RunStatus.QUEUED and held.wake_at is not None
        delays.append(held.wake_at - fake_clock.now())
        fake_clock.advance(delays[-1] - 0.5)
        assert await look() == 0
        fake_clock.advance(1)
        assert await look() == 1  # executed, dies
        assert len(lives) == before + 1
    fake_clock.advance(lease + 1)
    assert await look() == 1

    final = await runtime.get(run.run_id)
    assert final.status is RunStatus.FAILED
    assert len(lives) == 5
    for delay, leases in zip(delays, (0.5, 2, 8), strict=True):
        assert 0.5 * leases * lease <= delay <= 1.5 * leases * lease
    started = (await runtime.trace(run.run_id)).events_of("run.started")
    told = [
        (event.payload["takeovers"], event.payload.get("delay"))
        for event in started
        if "takeovers" in event.payload
    ]
    assert told == [
        (1, None),
        *[(n, pytest.approx(delay, abs=0.002)) for n, delay in zip((2, 3, 4), delays, strict=True)],
        (5, None),
    ]


async def test_the_last_try_of_a_call_is_not_held_back(db: Database, fake_clock: FakeClock) -> None:
    """With its own limit reached the call fails without being made, so there is nothing to wait for."""
    runtime = Runtime(db, clock=fake_clock, settings=RuntimeSettings(max_call_restarts=2))
    await runtime.migrate()

    @step
    async def poison() -> str:
        raise SimulatedCrash("in a step")

    async def work(ctx: Context, state: State) -> dict[str, Any]:
        return {"notes": [await poison(ctx)]}

    runtime.register(one_node(work))
    run = await runtime.start("loop", {}, scope=SCOPE)
    for _ in range(3):
        assert await runtime.worker(run_schedules=False).run_once() == 1
        fake_clock.advance(runtime.settings.lease_seconds + 1)

    final = await runtime.get(run.run_id)
    assert final.status is RunStatus.FAILED
    assert final.error is not None and final.error["message"].startswith("step 'poison'")


async def suspects(runtime: Runtime, work: Any, *, number: int = 2) -> tuple[Any, list[str]]:
    """A worker, and runs that two workers in a row have died with. All are due again."""
    runtime.register(one_node(work))
    runs = [(await runtime.start("loop", {}, scope=SCOPE)).run_id for _ in range(number)]
    clock = runtime.clock
    assert isinstance(clock, FakeClock)
    for _ in range(3):
        assert await runtime.worker(run_schedules=False, concurrency=number).run_once() == number
        clock.advance(runtime.settings.lease_seconds + 1)
    return runtime.worker(run_schedules=False, concurrency=number), runs


async def until(condition: Callable[[], Any]) -> None:
    for _ in range(500):
        if condition():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("it did not happen")


async def test_two_runs_that_may_kill_their_worker_are_not_executed_side_by_side(runtime: Runtime) -> None:
    deaths: list[str] = []
    entered: list[str] = []
    further, done = asyncio.Event(), asyncio.Event()

    async def work(ctx: Context, state: State) -> dict[str, Any]:
        if deaths.count(ctx.run_id) < 2:
            deaths.append(ctx.run_id)
            raise SimulatedCrash("the node's own code")
        entered.append(ctx.run_id)
        await further.wait()
        await ctx.now()
        await done.wait()
        return {"notes": ["done"]}

    worker, runs = await suspects(runtime, work)
    assert await worker._claim_more() == 2
    await until(lambda: len(worker._active) == 1 and entered)
    (at_work,) = entered
    (other,) = [run_id for run_id in runs if run_id != at_work]
    held = await runtime.get(other)
    assert held.status is RunStatus.QUEUED and held.wake_at is not None

    # Once the first one has got further than ever before, the other one may run beside it.
    further.set()
    await until(lambda: not worker._suspects)
    assert isinstance(runtime.clock, FakeClock)
    runtime.clock.set(held.wake_at + 1)
    assert await worker._claim_more() == 1
    await until(lambda: len(entered) == 2)
    assert sorted(worker.active_runs) == sorted(runs)
    done.set()
    await until(lambda: not worker._active)
    assert {(await runtime.get(run_id)).status for run_id in runs} == {RunStatus.COMPLETED}


async def test_a_run_that_hangs_does_not_keep_the_other_out_for_ever(
    db: Database, fake_clock: FakeClock
) -> None:
    runtime = Runtime(db, clock=fake_clock, settings=RuntimeSettings(lease_seconds=0.4))
    await runtime.migrate()
    deaths: list[str] = []
    entered: list[str] = []

    async def work(ctx: Context, state: State) -> dict[str, Any]:
        if deaths.count(ctx.run_id) < 2:
            deaths.append(ctx.run_id)
            raise SimulatedCrash("the node's own code")
        entered.append(ctx.run_id)
        await asyncio.sleep(3600)
        return {}

    worker, _ = await suspects(runtime, work)
    try:
        assert await worker._claim_more() == 2
        await until(lambda: len(worker._active) == 1 and entered)
        assert len(worker._suspects) == 1
        await until(lambda: not worker._suspects)  # two leases later
        assert len(worker._active) == 1
    finally:
        await worker._shutdown(0)


class Outage:
    """Runs that died with two workers in a row, though nothing is wrong with them."""

    def __init__(self, runtime: Runtime, clock: FakeClock) -> None:
        self.runtime = runtime
        self.clock = clock
        self.deaths: list[str] = []
        self.entered: list[str] = []
        self.gate = asyncio.Event()
        self.worker: Any = None
        self.runs: list[str] = []

    async def wait(self, run_id: str) -> dict[str, Any]:
        if self.deaths.count(run_id) < 2:
            self.deaths.append(run_id)
            raise SimulatedCrash("the machine was switched off")
        self.entered.append(run_id)
        await self.gate.wait()
        return {"notes": ["done"]}

    async def in_the_node(self, ctx: Context, state: State) -> dict[str, Any]:
        return await self.wait(ctx.run_id)

    async def in_a_step(self, ctx: Context, state: State) -> dict[str, Any]:
        return await step(self.wait)(ctx, ctx.run_id)

    async def happen(self, node: Any, number: int) -> None:
        self.worker, self.runs = await suspects(self.runtime, node, number=number)

    async def let_in(self) -> int:
        """How many of those that are due the worker executes side by side."""
        self.entered.clear()
        await self.worker._claim_more()
        await until(lambda: len(self.worker._active) == len(self.entered) > 0)
        return len(self.entered)

    async def get_further(self) -> None:
        self.gate.set()
        await until(lambda: not self.worker._active)
        self.gate.clear()
        self.clock.advance(self.runtime.settings.lease_seconds)

    async def let_in_and_get_further(self) -> int:
        number = await self.let_in()
        await self.get_further()
        return number

    async def all_completed(self) -> bool:
        return {(await self.runtime.get(run_id)).status for run_id in self.runs} == {RunStatus.COMPLETED}


async def test_many_runs_that_died_with_their_workers_are_soon_all_back_at_work(
    runtime: Runtime, fake_clock: FakeClock
) -> None:
    outage = Outage(runtime, fake_clock)
    await outage.happen(outage.in_the_node, 12)

    assert [await outage.let_in_and_get_further() for _ in range(3)] == [1, 2, 4]
    # The next ones have nothing to do with those.
    outage.worker._suspects._empty_since -= runtime.settings.lease_seconds + 1
    assert await outage.let_in_and_get_further() == 1
    assert await outage.let_in() == 2
    for active in list(outage.worker._active.values()):
        active.task.cancel()  # as the heartbeat does once another worker has the lease
    await until(lambda: not outage.worker._active)
    assert [await outage.let_in_and_get_further() for _ in range(3)] == [1, 2, 1]
    assert await outage.all_completed()


@pytest.mark.parametrize("limit", ["max_run_restarts", "max_call_restarts"])
async def test_a_run_in_its_last_try_has_hardly_any_others_beside_it(
    db: Database, fake_clock: FakeClock, limit: str
) -> None:
    """One more death and it has failed, so it should not die with one that is to blame."""
    runtime = Runtime(db, clock=fake_clock, settings=RuntimeSettings.model_validate({limit: 3}))
    await runtime.migrate()
    outage = Outage(runtime, fake_clock)
    await outage.happen(outage.in_the_node if limit == "max_run_restarts" else outage.in_a_step, 13)

    assert [await outage.let_in_and_get_further() for _ in range(11)] == [*[1] * 8, 2, 2, 1]
    assert await outage.all_completed()


def test_the_waits_differ_and_have_an_end() -> None:
    for number, mean in ((2, 15), (3, 60), (4, 240), (5, 600), (6, 600), (5000, 600)):
        waits = [hold_back_seconds(number, 30.0) for _ in range(200)]
        assert mean * 0.5 <= min(waits) < mean * 0.7
        assert mean * 1.3 < max(waits) <= mean * 1.5
