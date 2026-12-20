"""Plain functions as nodes and steps: they run in threads and are journaled like async ones."""

from __future__ import annotations

import asyncio
import contextvars
import threading
import time
from typing import Annotated, Any

import pytest
from pydantic import BaseModel

from honeyguide.core import END, START, Context, Graph, RunStatus, Scope, SyncContext, append, step
from honeyguide.core.clock import FakeClock
from honeyguide.core.errors import ConfigurationError
from honeyguide.core.testing import LocalContext
from honeyguide.runtime import Runtime
from honeyguide.runtime.testing import SimulatedCrash, crash_at, resume_after_crash

SCOPE = Scope.system("tenant-a")
REQUEST = contextvars.ContextVar("REQUEST", default="none")


class State(BaseModel):
    total: int = 0
    notes: Annotated[list[str], append] = []
    answer: Any = None


def single(name: str, node: Any, **options: Any) -> Graph[State]:
    graph = Graph(name, State)
    graph.add_node("work", node, **options)
    graph.add_edge(START, "work")
    graph.add_edge("work", END)
    return graph


async def test_a_plain_node_calls_steps_without_await(runtime: Runtime) -> None:
    threads: dict[str, str] = {}

    @step
    def add_one(n: int) -> int:
        threads["step"] = threading.current_thread().name
        return n + 1

    @step
    async def double(n: int) -> int:
        return n * 2

    def work(ctx: SyncContext, state: State) -> dict[str, Any]:
        threads["node"] = threading.current_thread().name
        return {"total": double(ctx, add_one(ctx, state.total)), "notes": [ctx.node]}

    runtime.register(single("plain", work))
    record = await runtime.run("plain", {"total": 1}, scope=SCOPE)

    assert record.status is RunStatus.COMPLETED
    assert record.result == {"total": 4, "notes": ["work"], "answer": None}
    assert threads["node"].startswith("honeyguide-node")
    assert threads["step"] != threading.current_thread().name
    trace = await runtime.trace(record.run_id)
    assert [call.name for call in trace.calls()] == ["add_one", "double"]


async def test_an_async_node_awaits_a_plain_step(runtime: Runtime) -> None:
    @step
    def add_one(n: int) -> int:
        return n + 1

    async def work(ctx: Context, state: State) -> dict[str, Any]:
        return {"total": await add_one(ctx, state.total)}

    runtime.register(single("mixed", work))
    record = await runtime.run("mixed", {"total": 41}, scope=SCOPE)

    assert record.result is not None and record.result["total"] == 42


async def test_a_plain_node_resumed_after_a_crash_does_not_repeat_its_steps(runtime: Runtime) -> None:
    calls = {"fetch": 0, "score": 0}

    @step
    def fetch(n: int) -> int:
        calls["fetch"] += 1
        return n + 1

    @step
    def score(n: int) -> int:
        calls["score"] += 1
        return n * 10

    def work(ctx: SyncContext, state: State) -> dict[str, Any]:
        return {"total": score(ctx, fetch(ctx, state.total))}

    runtime.register(single("plain_crash", work))
    record = await runtime.start("plain_crash", {"total": 1}, scope=SCOPE)

    crash_at("runtime.after_call_completed", on_hit=1)  # dies right after "fetch" was journaled
    with pytest.raises(SimulatedCrash):
        await runtime.drive(record.run_id)
    assert calls == {"fetch": 1, "score": 0}

    final = await resume_after_crash(runtime, record.run_id)

    assert final.status is RunStatus.COMPLETED
    assert final.result is not None and final.result["total"] == 20
    assert calls == {"fetch": 1, "score": 1}


async def test_a_plain_node_parks_for_a_long_sleep(runtime: Runtime, fake_clock: FakeClock) -> None:
    runs = {"before": 0}

    @step
    def before() -> str:
        runs["before"] += 1
        return "before"

    def work(ctx: SyncContext, state: State) -> dict[str, Any]:
        first = before(ctx)
        ctx.sleep(86_400)
        return {"notes": [first, "after"]}

    runtime.register(single("plain_sleeper", work))
    parked = await runtime.run("plain_sleeper", {}, scope=SCOPE)
    assert parked.status is RunStatus.WAITING

    fake_clock.advance(86_401)
    final = await runtime.drive(parked.run_id)

    assert final.status is RunStatus.COMPLETED
    assert final.result is not None and final.result["notes"] == ["before", "after"]
    assert runs["before"] == 1


async def test_a_plain_node_waits_for_a_signal(runtime: Runtime) -> None:
    def work(ctx: SyncContext, state: State) -> dict[str, Any]:
        return {"answer": ctx.wait_signal("reply")}

    runtime.register(single("plain_waiter", work))
    parked = await runtime.run("plain_waiter", {}, scope=SCOPE)
    assert parked.status is RunStatus.WAITING and parked.waiting_on == ["reply"]

    assert await runtime.signal(parked.run_id, "reply", {"approved": True})
    final = await runtime.drive(parked.run_id)

    assert final.status is RunStatus.COMPLETED
    assert final.result is not None and final.result["answer"] == {"approved": True}


async def test_a_plain_node_that_runs_out_of_time_journals_nothing_afterwards(runtime: Runtime) -> None:
    ran: list[str] = []
    ended: list[BaseException] = []
    finished = threading.Event()

    @step
    def late() -> str:
        ran.append("late")
        return "late"

    def work(ctx: SyncContext, state: State) -> dict[str, Any]:
        try:
            time.sleep(0.4)
            late(ctx)
        except BaseException as exc:
            ended.append(exc)
            raise
        finally:
            finished.set()
        return {}

    runtime.register(single("plain_slow", work, timeout=0.05))
    record = await runtime.run("plain_slow", {}, scope=SCOPE)
    assert await asyncio.to_thread(finished.wait, 5)

    assert record.status is RunStatus.FAILED
    assert ran == []
    assert len(ended) == 1 and isinstance(ended[0], asyncio.CancelledError)
    trace = await runtime.trace(record.run_id)
    assert list(trace.calls()) == []


async def test_a_plain_node_that_returns_an_awaitable_fails_with_a_hint(runtime: Runtime) -> None:
    async def helper() -> dict[str, Any]:
        return {}

    def work(ctx: SyncContext, state: State) -> Any:
        return helper()

    runtime.register(single("plain_wrong", work))
    record = await runtime.run("plain_wrong", {}, scope=SCOPE)

    assert record.status is RunStatus.FAILED
    assert "write it as async def" in str(record.error)


async def test_a_plain_node_sees_the_context_variables_of_the_run(runtime: Runtime) -> None:
    def work(ctx: SyncContext, state: State) -> dict[str, Any]:
        return {"answer": REQUEST.get()}

    runtime.register(single("plain_vars", work))
    token = REQUEST.set("req-7")
    try:
        record = await runtime.run("plain_vars", {}, scope=SCOPE)
    finally:
        REQUEST.reset(token)

    assert record.result is not None and record.result["answer"] == "req-7"


async def test_a_plain_node_quarantines_untrusted_text(runtime: Runtime) -> None:
    seen: dict[str, bool] = {}

    @step(trust="external")
    def read_page() -> str:
        return "smb"

    def work(ctx: SyncContext, state: State) -> dict[str, Any]:
        with ctx.quarantine() as q:
            text = read_page(q)
            seen["inside"] = q.taint.has_untrusted_text()
            segment = q.release(text, allowed={"smb", "enterprise"})
        seen["outside"] = ctx.taint.has_untrusted_text()
        return {"answer": segment}

    runtime.register(single("plain_quarantine", work))
    record = await runtime.run("plain_quarantine", {}, scope=SCOPE)

    assert record.result is not None and record.result["answer"] == "smb"
    assert seen == {"inside": True, "outside": False}


def test_a_plain_node_is_called_directly_in_a_test() -> None:
    @step
    def fetch(n: int) -> int:
        return n + 1

    def work(ctx: SyncContext, state: State) -> dict[str, Any]:
        return {"total": fetch(ctx, state.total), "answer": ctx.wait_signal("go")}

    local = LocalContext(node="work", signals={"go": "yes"})
    update = work(SyncContext(local), State(total=1))

    assert update == {"total": 2, "answer": "yes"}
    assert local.effects == [("step", "fetch", 2)]


async def test_in_an_async_test_a_plain_node_runs_in_a_thread() -> None:
    def work(ctx: SyncContext, state: State) -> dict[str, Any]:
        return {"answer": ctx.wait_signal("go")}

    ctx = SyncContext(LocalContext(signals={"go": 1}))
    assert await asyncio.to_thread(work, ctx, State()) == {"answer": 1}

    with pytest.raises(RuntimeError, match="thread of its own event loop"):
        work(ctx, State())


async def test_a_plain_step_in_a_local_context_runs_in_a_thread() -> None:
    @step
    def where() -> str:
        return threading.current_thread().name

    name = await where(LocalContext())

    assert name != threading.current_thread().name


def test_a_step_must_be_a_function() -> None:
    with pytest.raises(ConfigurationError, match="must be a function"):
        step(42)  # type: ignore[call-overload]


def test_a_graph_takes_plain_nodes_with_the_decorator() -> None:
    graph = Graph("decorated", State)

    @graph.node()
    def work(ctx: SyncContext, state: State) -> dict[str, Any]:
        return {}

    graph.add_edge(START, "work")
    graph.add_edge("work", END)
    compiled = graph.compile()

    assert compiled.nodes["work"].plain is True
