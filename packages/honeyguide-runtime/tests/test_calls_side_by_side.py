"""Calls that a node starts side by side, when one of them has to wait.

A node may start several calls at once with ``asyncio.gather``. If one of them parks the
run, the others are still in flight at that moment. They are finished and journaled
before the run parks, so that none of them is made a second time when the run wakes.
"""

from __future__ import annotations

import asyncio
from typing import Annotated, Any

import pytest
from pydantic import BaseModel

from honeyguide.core import (
    END,
    START,
    Context,
    Graph,
    Message,
    ModelRequest,
    ModelResponse,
    RunStatus,
    Scope,
    append,
    step,
)
from honeyguide.core.clock import FakeClock
from honeyguide.core.db import Database
from honeyguide.core.errors import RateLimitedError
from honeyguide.core.testing import ScriptedModel
from honeyguide.runtime import Runtime, RuntimeSettings

SCOPE = Scope.system("tenant-a")


class State(BaseModel):
    notes: Annotated[list[str], append] = []


def single(name: str, node: Any) -> Graph[State]:
    graph = Graph(name, State)
    graph.add_node("work", node)
    graph.add_edge(START, "work")
    graph.add_edge("work", END)
    return graph


def slow_step(calls: list[str]) -> Any:
    """A step that is still running when a wait beside it has already parked the run."""

    @step
    async def fetch(name: str) -> str:
        calls.append(f"{name} started")
        await asyncio.sleep(0.05)
        calls.append(f"{name} done")
        return name.upper()

    return fetch


async def test_a_call_in_flight_is_finished_before_the_run_parks(runtime: Runtime) -> None:
    calls: list[str] = []
    fetch = slow_step(calls)

    async def work(ctx: Context, state: State) -> dict[str, Any]:
        fetched, reply = await asyncio.gather(ctx.step(fetch, "a"), ctx.wait_signal("go"))
        return {"notes": [fetched, str(reply)]}

    runtime.register(single("beside-a-wait", work))
    parked = await runtime.run("beside-a-wait", {}, scope=SCOPE)

    assert parked.status is RunStatus.WAITING
    assert calls == ["a started", "a done"]  # finished, not left running behind a parked run
    types = [event.type for event in (await runtime.trace(parked.run_id)).events]
    assert types.index("call.completed") < types.index("run.parked")

    await runtime.signal(parked.run_id, "go", "yes")
    final = await runtime.drive(parked.run_id)

    assert final.status is RunStatus.COMPLETED
    assert final.result == {"notes": ["A", "yes"]}
    assert calls == ["a started", "a done"]  # and not made again


async def test_a_model_call_beside_one_that_has_to_back_off_is_made_once(
    db: Database, fake_clock: FakeClock
) -> None:
    asked: list[str] = []

    async def answer(request: ModelRequest) -> ModelResponse:
        prompt = request.messages[-1].text()
        asked.append(prompt)
        if prompt == "first" and asked.count("first") == 1:
            await asyncio.sleep(0.01)  # the second call starts in the meantime
            raise RateLimitedError(retry_after=60)
        await asyncio.sleep(0.05)  # and is in flight when the first one gives up for now
        return ModelResponse(content=prompt.upper())

    runtime = Runtime(
        db,
        clock=fake_clock,
        model=ScriptedModel(answer),
        settings=RuntimeSettings(on_code_change="allow"),
    )
    await runtime.migrate()

    async def work(ctx: Context, state: State) -> dict[str, Any]:
        first, second = await asyncio.gather(
            ctx.model(ModelRequest(messages=[Message.user("first")])),
            ctx.model(ModelRequest(messages=[Message.user("second")])),
        )
        return {"notes": [first.content, second.content]}

    runtime.register(single("two-models", work))
    parked = await runtime.run("two-models", {}, scope=SCOPE)

    assert parked.status is RunStatus.WAITING
    assert parked.wake_at == pytest.approx(fake_clock.now() + 60)
    assert asked == ["first", "second"]

    fake_clock.advance(61)
    final = await runtime.drive(parked.run_id)

    assert final.status is RunStatus.COMPLETED
    assert final.result == {"notes": ["FIRST", "SECOND"]}
    # The answer to the second call was in the journal. It was not asked for, or paid for, again.
    assert asked == ["first", "second", "first"]


async def test_a_call_that_has_not_begun_when_the_visit_parks_is_made_when_the_run_wakes(
    runtime: Runtime, fake_clock: FakeClock
) -> None:
    calls: list[str] = []
    fetch = slow_step(calls)

    async def work(ctx: Context, state: State) -> dict[str, Any]:
        # The timer asks to park before the step has begun.
        _, fetched = await asyncio.gather(ctx.sleep(3600), ctx.step(fetch, "a"))
        return {"notes": [fetched]}

    runtime.register(single("step-after-a-timer", work))
    parked = await runtime.run("step-after-a-timer", {}, scope=SCOPE)
    await asyncio.sleep(0.1)  # anything left running behind the parked run would show up now

    assert parked.status is RunStatus.WAITING
    assert calls in ([], ["a started", "a done"])  # begun and finished, or not begun at all
    before = list(calls)

    fake_clock.advance(3601)
    final = await runtime.drive(parked.run_id)

    assert final.status is RunStatus.COMPLETED
    assert final.result == {"notes": ["A"]}
    assert calls == (before or ["a started", "a done"])  # made once either way


async def test_a_chain_of_calls_beside_a_wait_is_refused_when_the_run_wakes(runtime: Runtime) -> None:
    """Calls are numbered in the order they start. Only single calls may run side by side."""
    calls: list[str] = []
    fetch = slow_step(calls)

    async def work(ctx: Context, state: State) -> dict[str, Any]:
        async def chain() -> list[str]:
            first = await ctx.step(fetch, "a")
            second = await ctx.step(fetch, "b")  # comes up while the visit is parking
            return [first, second]

        fetched, _ = await asyncio.gather(chain(), ctx.wait_signal("go"))
        return {"notes": fetched}

    runtime.register(single("chain-beside-a-wait", work))
    parked = await runtime.run("chain-beside-a-wait", {}, scope=SCOPE)
    await asyncio.sleep(0.15)  # anything left running behind the parked run would show up now

    # Nothing new was started once the visit had asked to park.
    assert parked.status is RunStatus.WAITING
    assert calls == ["a started", "a done"]

    await runtime.signal(parked.run_id, "go")
    final = await runtime.drive(parked.run_id)

    # The second step now comes up before the wait, which the journal has as call 2. The
    # runtime does not guess which call is which.
    assert final.status is RunStatus.FAILED
    assert final.error is not None and final.error["type"] == "NonDeterminismError"
    assert "side by side" in final.error["message"]
    assert calls == ["a started", "a done"]


async def test_two_waits_side_by_side_wake_the_run_for_the_first_of_them(
    runtime: Runtime, fake_clock: FakeClock
) -> None:
    async def work(ctx: Context, state: State) -> dict[str, Any]:
        _, reply = await asyncio.gather(ctx.sleep(3600), ctx.wait_signal("go"))
        return {"notes": [str(reply)]}

    runtime.register(single("two-waits", work))
    parked = await runtime.run("two-waits", {}, scope=SCOPE)

    assert parked.status is RunStatus.WAITING
    assert parked.wake_at == pytest.approx(fake_clock.now() + 3600)
    assert parked.waiting_on == ["go"]

    # The signal wakes the run. The timer is not due, so the run parks again, for the timer alone.
    await runtime.signal(parked.run_id, "go", "yes")
    again = await runtime.drive(parked.run_id)
    assert again.status is RunStatus.WAITING
    assert again.waiting_on == []

    fake_clock.advance(3601)
    final = await runtime.drive(parked.run_id)

    assert final.status is RunStatus.COMPLETED
    assert final.result == {"notes": ["yes"]}


async def test_a_task_group_with_a_wait_in_it_parks_the_run(runtime: Runtime) -> None:
    calls: list[str] = []

    @step
    async def fetch(name: str) -> str:
        calls.append(name)
        return name.upper()

    async def work(ctx: Context, state: State) -> dict[str, Any]:
        async with asyncio.TaskGroup() as group:
            fetched = group.create_task(ctx.step(fetch, "a"))
            reply = group.create_task(ctx.wait_signal("go"))
        return {"notes": [fetched.result(), str(reply.result())]}

    runtime.register(single("task-group", work))
    parked = await runtime.run("task-group", {}, scope=SCOPE)

    # The group raises a group of exceptions, not the request to park itself.
    assert parked.status is RunStatus.WAITING
    assert parked.waiting_on == ["go"]

    await runtime.signal(parked.run_id, "go", "yes")
    final = await runtime.drive(parked.run_id)

    assert final.status is RunStatus.COMPLETED
    assert final.result == {"notes": ["A", "yes"]}
    # A task group cancels what is in flight when one task has to wait, so the step may have
    # been made again. With asyncio.gather it is made once.
    assert 1 <= len(calls) <= 2


async def test_an_error_beside_a_wait_is_still_an_error(runtime: Runtime) -> None:
    @step
    async def broken() -> str:
        raise ValueError("no such record")

    async def work(ctx: Context, state: State) -> dict[str, Any]:
        await asyncio.gather(ctx.wait_signal("go"), ctx.step(broken))
        return {}

    runtime.register(single("error-beside-a-wait", work))
    parked = await runtime.run("error-beside-a-wait", {}, scope=SCOPE)

    # The wait parked the run first, and the failure of the step is in the journal.
    assert parked.status is RunStatus.WAITING

    await runtime.signal(parked.run_id, "go")
    final = await runtime.drive(parked.run_id)

    assert final.status is RunStatus.FAILED
    assert final.error is not None and "no such record" in final.error["message"]


async def test_a_call_in_flight_beside_one_that_fails_is_finished_before_the_node_fails(
    runtime: Runtime,
) -> None:
    calls: list[str] = []
    fetch = slow_step(calls)
    records: dict[str, str] = {}

    @step
    async def look_up(key: str) -> str:
        if key not in records:
            raise ValueError("no such record")
        return records[key]

    async def work(ctx: Context, state: State) -> dict[str, Any]:
        fetched, found = await asyncio.gather(ctx.step(fetch, "a"), ctx.step(look_up, "b"))
        return {"notes": [fetched, found]}

    runtime.register(single("beside-a-failure", work))
    failed = await runtime.run("beside-a-failure", {}, scope=SCOPE)
    await asyncio.sleep(0.1)  # anything left running behind the failed run would show up now

    assert failed.status is RunStatus.FAILED
    assert failed.error is not None and "no such record" in failed.error["message"]
    assert calls == ["a started", "a done"]
    events = (await runtime.trace(failed.run_id)).events
    completed = [event for event in events if event.type == "call.completed"]
    assert [event.payload["output"] for event in completed] == ["A"]
    types = [event.type for event in events]
    assert types.index("call.completed") < types.index("node.failed")

    # An operator repairs the cause and retries. The call that had finished is not made again.
    records["b"] = "B"
    assert await runtime.retry(failed.run_id)
    final = await runtime.drive(failed.run_id)

    assert final.status is RunStatus.COMPLETED
    assert final.result == {"notes": ["A", "B"]}
    assert calls == ["a started", "a done"]


async def test_a_retry_makes_again_the_call_that_failed_even_when_a_later_numbered_call_finished(
    runtime: Runtime,
) -> None:
    calls: list[str] = []
    fetch = slow_step(calls)
    records: dict[str, str] = {}

    @step
    async def look_up(key: str) -> str:
        await asyncio.sleep(0.1)  # fails after the call beside it, which has the higher number, is done
        if key not in records:
            raise ValueError("no such record")
        return records[key]

    async def work(ctx: Context, state: State) -> dict[str, Any]:
        found, fetched = await asyncio.gather(ctx.step(look_up, "b"), ctx.step(fetch, "a"))
        return {"notes": [found, fetched]}

    runtime.register(single("failure-numbered-first", work))
    failed = await runtime.run("failure-numbered-first", {}, scope=SCOPE)
    assert failed.status is RunStatus.FAILED
    types = [event.type for event in (await runtime.trace(failed.run_id)).events]
    assert types.index("call.completed") < types.index("call.failed")

    records["b"] = "B"
    assert await runtime.retry(failed.run_id)
    final = await runtime.drive(failed.run_id)

    assert final.status is RunStatus.COMPLETED
    assert final.result == {"notes": ["B", "A"]}
    assert calls == ["a started", "a done"]


async def test_the_time_limit_of_a_node_covers_the_wait_for_its_calls(runtime: Runtime) -> None:
    calls: list[str] = []

    @step
    async def stuck() -> str:
        calls.append("started")
        try:
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            calls.append("cancelled")
            raise
        return "never"

    async def work(ctx: Context, state: State) -> dict[str, Any]:
        await asyncio.gather(ctx.step(stuck), ctx.wait_signal("go"))
        return {}

    graph = Graph("stuck-beside-a-wait", State)
    graph.add_node("work", work, timeout=0.2)
    graph.add_edge(START, "work")
    graph.add_edge("work", END)
    runtime.register(graph)

    failed = await runtime.run("stuck-beside-a-wait", {}, scope=SCOPE)
    await asyncio.sleep(0.05)

    # The run does not park with a call in flight, and the node does not wait for ever.
    assert failed.status is RunStatus.FAILED
    assert failed.error is not None and failed.error["type"] == "TimeoutError"
    assert calls == ["started", "cancelled"]


async def test_a_call_the_node_never_waited_for_ends_with_the_node(runtime: Runtime) -> None:
    calls: list[str] = []
    strays: list[asyncio.Task[Any]] = []

    @step
    async def slow() -> str:
        calls.append("started")
        await asyncio.sleep(30)
        calls.append("done")
        return "late"

    async def work(ctx: Context, state: State) -> dict[str, Any]:
        strays.append(asyncio.create_task(ctx.step(slow)))
        await asyncio.sleep(0.01)
        return {"notes": ["returned"]}

    runtime.register(single("fire-and-forget", work))
    final = await runtime.run("fire-and-forget", {}, scope=SCOPE)
    await asyncio.wait(strays, timeout=1)

    assert final.status is RunStatus.COMPLETED
    assert strays[0].cancelled()  # nothing of a node goes on once the node has ended
    assert calls == ["started"]
