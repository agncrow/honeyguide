"""Retention: runs that ended long enough ago are deleted whole, with their journal."""

from __future__ import annotations

import datetime as dt
from typing import Any

import pytest
from pydantic import BaseModel

from honeyguide.core import END, START, Context, Graph, RunStatus, Scope
from honeyguide.core.clock import FakeClock
from honeyguide.core.errors import NotFoundError
from honeyguide.runtime import PruneReport, Runtime

DAY = 86_400.0
A = Scope.system("tenant-a")
B = Scope.system("tenant-b")


class State(BaseModel):
    answer: Any = None


async def work(ctx: Context, state: State) -> dict[str, Any]:
    return {"answer": "done"}


async def waits(ctx: Context, state: State) -> dict[str, Any]:
    return {"answer": await ctx.wait_signal("reply")}


def single(name: str, node: Any) -> Graph[State]:
    graph = Graph(name, State)
    graph.add_node("work", node)
    graph.add_edge(START, "work")
    graph.add_edge("work", END)
    return graph


@pytest.fixture
async def rt(runtime: Runtime) -> Runtime:
    runtime.register(single("work", work))
    runtime.register(single("other", work))
    runtime.register(single("waiter", waits))
    return runtime


async def journal_of(rt: Runtime, run_id: str) -> int:
    return int(await rt.db.fetch_val("SELECT COUNT(*) FROM hg_journal WHERE run_id = :id", {"id": run_id}))


async def gone(rt: Runtime, run_id: str) -> bool:
    try:
        await rt.get(run_id)
    except NotFoundError:
        return True
    return False


async def test_runs_that_ended_long_ago_go_whole_and_the_rest_stay(
    rt: Runtime, fake_clock: FakeClock
) -> None:
    done = await rt.run("work", {}, scope=A)
    answered = await rt.start("waiter", {}, scope=A)
    await rt.signal(answered.run_id, "reply", "yes")
    answered = await rt.drive(answered.run_id)
    cancelled = await rt.run("waiter", {}, scope=A)
    await rt.cancel(cancelled.run_id)
    cancelled = await rt.drive(cancelled.run_id)
    waiting = await rt.run("waiter", {}, scope=A)
    assert [run.status for run in (done, answered, cancelled, waiting)] == [
        RunStatus.COMPLETED,
        RunStatus.COMPLETED,
        RunStatus.CANCELLED,
        RunStatus.WAITING,
    ]
    old = [done.run_id, answered.run_id, cancelled.run_id]
    entries = sum([await journal_of(rt, run_id) for run_id in old])
    fake_clock.advance(10 * DAY)
    recent = await rt.run("work", {}, scope=A)

    preview = await rt.prune(dt.timedelta(days=7), dry_run=True)
    assert preview == PruneReport(
        cutoff=fake_clock.now() - 7 * DAY, dry_run=True, runs=3, journal_entries=entries, signals=1
    )
    assert not any([await gone(rt, run_id) for run_id in old])

    report = await rt.prune(7 * DAY)
    assert report.model_dump(exclude={"cutoff"}) == {
        "dry_run": False,
        "runs": 3,
        "journal_entries": entries,
        "signals": 1,
        "held": 0,
    }
    assert all([await gone(rt, run_id) for run_id in old])
    assert sum([await journal_of(rt, run_id) for run_id in old]) == 0
    assert await rt.db.fetch_val("SELECT COUNT(*) FROM hg_signals") == 0
    # A run that has not ended is kept however old it is, and so is a recent one.
    assert (await rt.get(waiting.run_id)).status is RunStatus.WAITING
    assert await journal_of(rt, waiting.run_id) > 0
    assert (await rt.get(recent.run_id)).status is RunStatus.COMPLETED
    assert (await rt.prune(7 * DAY)).runs == 0


async def test_a_held_run_stays_and_filters_narrow_what_goes(rt: Runtime, fake_clock: FakeClock) -> None:
    held = await rt.run("work", {}, scope=A, tags={"legal_hold": "case 42"})
    a_work = await rt.run("work", {}, scope=A)
    a_other = await rt.run("other", {}, scope=A)
    b_work = await rt.run("work", {}, scope=B)
    fake_clock.advance(DAY)

    assert (await rt.prune(0, tenant="tenant-a", workflow="other")).runs == 1
    assert await gone(rt, a_other.run_id)
    only_a = await rt.prune(0, tenant="tenant-a")
    assert (only_a.runs, only_a.held) == (1, 1)
    assert await gone(rt, a_work.run_id)
    assert not await gone(rt, b_work.run_id)
    assert (await rt.prune(0, statuses=["failed"])).runs == 0
    assert not await gone(rt, b_work.run_id)

    everything = await rt.prune(0, keep_tag=None)
    assert (everything.runs, everything.held) == (2, 0)
    assert await gone(rt, held.run_id)


async def test_a_prune_goes_in_batches_and_refuses_what_it_cannot_do(
    rt: Runtime, fake_clock: FakeClock
) -> None:
    runs = [await rt.run("work", {}, scope=A) for _ in range(5)]
    fake_clock.advance(DAY)

    assert (await rt.prune(0, batch_size=2)).runs == 5
    assert all([await gone(rt, run.run_id) for run in runs])
    with pytest.raises(ValueError, match="negative"):
        await rt.prune(-1)
    with pytest.raises(ValueError, match="only runs that have ended"):
        await rt.prune(0, statuses=["waiting"])
    with pytest.raises(ValueError, match="batch_size"):
        await rt.prune(0, batch_size=0)


async def test_a_retried_run_is_no_longer_ended_so_it_stays(rt: Runtime, fake_clock: FakeClock) -> None:
    run = await rt.run("waiter", {}, scope=A)
    await rt.cancel(run.run_id)
    await rt.drive(run.run_id)
    await rt.db.execute("UPDATE hg_runs SET status = 'failed' WHERE run_id = :id", {"id": run.run_id})
    assert await rt.retry(run.run_id)
    fake_clock.advance(DAY)

    assert (await rt.prune(0)).runs == 0
    assert (await rt.get(run.run_id)).status is RunStatus.QUEUED
