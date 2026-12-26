"""Graphs executed by the durable engine: paths, state, handoffs, terminal states."""

from __future__ import annotations

import asyncio
from typing import Annotated, Any, ClassVar

import pytest
from pydantic import BaseModel, ConfigDict, Field, model_validator

from honeyguide.core import (
    END,
    START,
    Budget,
    Command,
    Context,
    Escalate,
    Graph,
    Handoff,
    Reducer,
    RunStatus,
    Scope,
    Send,
    Stop,
    append,
    step,
)
from honeyguide.core.clock import FakeClock
from honeyguide.core.errors import CallFailedError, NotFoundError, ValidationFailedError
from honeyguide.core.provenance import TrustLevel
from honeyguide.runtime import Runtime

SCOPE = Scope.system("tenant-a")


class State(BaseModel):
    value: int = 0
    notes: Annotated[list[str], append] = []
    route: str = ""


class Work(Handoff):
    schema_version: ClassVar[str] = "1"
    item: int


@step
async def add_one(n: int) -> int:
    return n + 1


async def test_sequential_graph_runs_to_completion(runtime: Runtime) -> None:
    async def first(ctx: Context, state: State) -> dict[str, Any]:
        return {"value": await add_one(ctx, state.value), "notes": ["first"]}

    async def second(ctx: Context, state: State) -> dict[str, Any]:
        return {"value": await add_one(ctx, state.value), "notes": ["second"]}

    graph = Graph("seq", State)
    graph.add_node("first", first)
    graph.add_node("second", second)
    graph.add_edge(START, "first")
    graph.add_edge("first", "second")
    graph.add_edge("second", END)
    runtime.register(graph)

    record = await runtime.run("seq", {"value": 1}, scope=SCOPE)

    assert record.status is RunStatus.COMPLETED
    assert record.result == {"value": 3, "notes": ["first", "second"], "route": ""}
    assert record.state == record.result
    assert record.superstep == 2
    trace = await runtime.trace(record.run_id)
    assert trace.node_path() == ["first", "second"]
    assert trace.trajectory() == ["first/step:add_one", "second/step:add_one"]
    assert [e.seq for e in trace.events] == list(range(1, len(trace.events) + 1))
    assert trace.events[0].type == "run.created"
    assert trace.events[-1].type == "run.completed"


async def test_parallel_branches_join_and_merge_through_reducers(runtime: Runtime) -> None:
    order: list[str] = []

    def branch(name: str) -> Any:
        async def run(ctx: Context, state: State) -> dict[str, Any]:
            order.append(name)
            return {"notes": [name]}

        return run

    async def join(ctx: Context, state: State) -> dict[str, Any]:
        return {"value": len(state.notes)}

    graph = Graph("fan", State)
    graph.add_node("split", branch("split"))
    graph.add_node("left", branch("left"))
    graph.add_node("right", branch("right"))
    graph.add_node("join", join)
    graph.add_edge(START, "split")
    graph.add_edge("split", "left")
    graph.add_edge("split", "right")
    graph.add_edge(["left", "right"], "join")
    graph.add_edge("join", END)
    runtime.register(graph)

    record = await runtime.run("fan", {}, scope=SCOPE)

    assert record.status is RunStatus.COMPLETED
    assert record.result is not None
    assert record.result["notes"] == ["split", "left", "right"]
    assert record.result["value"] == 3
    trace = await runtime.trace(record.run_id)
    assert [v.visit for v in trace.visits()] == ["0.0:split", "1.0:left", "1.1:right", "2.0:join"]


async def test_two_branches_writing_one_plain_field_fail_the_run(runtime: Runtime) -> None:
    def writer(value: int) -> Any:
        async def run(ctx: Context, state: State) -> dict[str, Any]:
            return {"value": value}

        return run

    graph = Graph("clash", State)
    graph.add_node("a", writer(1))
    graph.add_node("b", writer(2))
    graph.add_edge(START, "a")
    graph.add_edge(START, "b")
    graph.add_edge("a", END)
    graph.add_edge("b", END)
    runtime.register(graph)

    record = await runtime.run("clash", {}, scope=SCOPE)

    assert record.status is RunStatus.FAILED
    assert record.error is not None
    assert record.error["type"] == "ConcurrentUpdateError"


async def test_conditional_edges_and_command_goto(runtime: Runtime) -> None:
    async def classify(ctx: Context, state: State) -> dict[str, Any]:
        return {"route": "big" if state.value > 10 else "small"}

    async def big(ctx: Context, state: State) -> Command:
        return Command(update={"notes": ["big"]}, goto="finish")

    async def small(ctx: Context, state: State) -> dict[str, Any]:
        return {"notes": ["small"]}

    async def finish(ctx: Context, state: State) -> dict[str, Any]:
        return {"notes": ["finish"]}

    graph = Graph("cond", State)
    graph.add_node("classify", classify)
    graph.add_node("big", big, destinations=["finish"])
    graph.add_node("small", small)
    graph.add_node("finish", finish)
    graph.add_edge(START, "classify")
    graph.add_conditional_edges("classify", lambda s: s.route, {"big": "big", "small": "small"})
    graph.add_edge("small", END)
    graph.add_edge("finish", END)
    runtime.register(graph)

    big_run = await runtime.run("cond", {"value": 50}, scope=SCOPE)
    small_run = await runtime.run("cond", {"value": 5}, scope=SCOPE)

    assert big_run.result is not None and big_run.result["notes"] == ["big", "finish"]
    assert small_run.result is not None and small_run.result["notes"] == ["small"]


async def test_goto_outside_declared_destinations_fails(runtime: Runtime) -> None:
    async def rogue(ctx: Context, state: State) -> Command:
        return Command(goto="other")

    async def other(ctx: Context, state: State) -> None:
        return None

    graph = Graph("rogue", State)
    graph.add_node("rogue", rogue)
    graph.add_node("other", other)
    graph.add_edge(START, "rogue")
    graph.add_edge("rogue", "other")
    graph.add_edge("other", END)
    runtime.register(graph)

    record = await runtime.run("rogue", {}, scope=SCOPE)

    assert record.status is RunStatus.FAILED
    assert record.error is not None
    assert record.error["type"] == "GraphError"
    assert "declared destinations" in record.error["message"]


async def test_typed_handoff_is_delivered_and_journaled(runtime: Runtime) -> None:
    received: list[Handoff | None] = []

    async def sender(ctx: Context, state: State) -> Command:
        return Command(goto="receiver", handoff=Work(item=7, reason="needs work"))

    async def receiver(ctx: Context, state: State) -> dict[str, Any]:
        received.append(ctx.handoff)
        assert isinstance(ctx.handoff, Work)
        return {"value": ctx.handoff.item}

    graph = Graph("handoff", State)
    graph.add_node("sender", sender, destinations=["receiver"])
    graph.add_node("receiver", receiver, accepts=Work)
    graph.add_edge(START, "sender")
    graph.add_edge("receiver", END)
    runtime.register(graph)

    record = await runtime.run("handoff", {}, scope=SCOPE)

    assert record.status is RunStatus.COMPLETED
    assert record.result is not None and record.result["value"] == 7
    assert isinstance(received[0], Work)
    envelopes = (await runtime.trace(record.run_id)).handoffs()
    assert len(envelopes) == 1
    assert envelopes[0]["source"] == "sender" and envelopes[0]["target"] == "receiver"
    assert envelopes[0]["payload"]["item"] == 7
    assert "tenant_id" not in envelopes[0]["payload"]


async def test_handoff_of_the_wrong_type_fails_the_sender(runtime: Runtime) -> None:
    class Other(Handoff):
        text: str

    async def sender(ctx: Context, state: State) -> Command:
        return Command(goto="receiver", handoff=Other(text="hello"))

    async def receiver(ctx: Context, state: State) -> None:
        return None

    graph = Graph("badhandoff", State)
    graph.add_node("sender", sender, destinations=["receiver"])
    graph.add_node("receiver", receiver, accepts=Work)
    graph.add_edge(START, "sender")
    graph.add_edge("receiver", END)
    runtime.register(graph)

    record = await runtime.run("badhandoff", {}, scope=SCOPE)

    assert record.status is RunStatus.FAILED
    assert record.error is not None
    assert record.error["node"] == "sender"
    assert record.error["type"] == "ValidationFailedError"


async def test_send_fans_out_one_visit_per_item(runtime: Runtime) -> None:
    async def plan(ctx: Context, state: State) -> Command:
        return Command(goto=[Send("work", Work(item=i)) for i in (1, 2, 3)])

    async def work(ctx: Context, state: State) -> dict[str, Any]:
        assert isinstance(ctx.handoff, Work)
        return {"notes": [f"item-{ctx.handoff.item}"]}

    graph = Graph("map", State)
    graph.add_node("plan", plan, destinations=["work"])
    graph.add_node("work", work, accepts=Work)
    graph.add_edge(START, "plan")
    graph.add_edge("work", END)
    runtime.register(graph)

    record = await runtime.run("map", {}, scope=SCOPE)

    assert record.result is not None
    assert record.result["notes"] == ["item-1", "item-2", "item-3"]
    trace = await runtime.trace(record.run_id)
    assert [v.visit for v in trace.visits()][1:] == ["1.0:work", "1.1:work", "1.2:work"]


async def test_stop_and_escalate_end_the_run_in_explicit_states(runtime: Runtime) -> None:
    async def stopper(ctx: Context, state: State) -> Stop:
        return Stop(reason="nothing to do", update={"notes": ["stopped"]})

    async def escalator(ctx: Context, state: State) -> Escalate:
        return Escalate(reason="needs a person", to="sales-ops")

    for name, node in (("stopper", stopper), ("escalator", escalator)):
        graph = Graph(name, State)
        graph.add_node("only", node)
        graph.add_edge(START, "only")
        graph.add_edge("only", END)
        runtime.register(graph)

    stopped = await runtime.run("stopper", {}, scope=SCOPE)
    escalated = await runtime.run("escalator", {}, scope=SCOPE)

    assert stopped.status is RunStatus.STOPPED
    assert stopped.result is not None and stopped.result["notes"] == ["stopped"]
    assert escalated.status is RunStatus.ESCALATED
    last = (await runtime.trace(escalated.run_id)).events[-1]
    assert last.type == "run.escalated"
    assert last.payload == {"reason": "needs a person", "to": "sales-ops"}
    # A run that ended on purpose cannot be retried into a different outcome.
    assert await runtime.retry(stopped.run_id) is False


async def test_loop_is_bounded_by_max_supersteps(runtime: Runtime) -> None:
    async def spin(ctx: Context, state: State) -> dict[str, Any]:
        return {"value": state.value + 1}

    graph = Graph("spin", State, max_supersteps=5)
    graph.add_node("spin", spin)
    graph.add_edge(START, "spin")
    graph.add_edge("spin", "spin")
    runtime.register(graph)

    record = await runtime.run("spin", {}, scope=SCOPE)

    assert record.status is RunStatus.STOPPED
    assert record.state["value"] == 5
    assert "max_supersteps" in (await runtime.trace(record.run_id)).events[-1].payload["reason"]


async def test_run_budget_stops_the_run(runtime: Runtime) -> None:
    async def spin(ctx: Context, state: State) -> dict[str, Any]:
        return {"value": state.value + 1}

    graph = Graph("budgeted", State, budget=Budget(max_iterations=3))
    graph.add_node("spin", spin)
    graph.add_edge(START, "spin")
    graph.add_edge("spin", "spin")
    runtime.register(graph)

    record = await runtime.run("budgeted", {}, scope=SCOPE)

    assert record.status is RunStatus.STOPPED
    assert record.state["value"] == 3


async def test_invalid_input_and_unknown_fields_are_rejected(runtime: Runtime) -> None:
    async def writer(ctx: Context, state: State) -> dict[str, Any]:
        return {"nope": 1}

    graph = Graph("strict", State)
    graph.add_node("writer", writer)
    graph.add_edge(START, "writer")
    graph.add_edge("writer", END)
    runtime.register(graph)

    with pytest.raises(ValidationFailedError):
        await runtime.start("strict", {"value": "not a number"}, scope=SCOPE)

    record = await runtime.run("strict", {}, scope=SCOPE)
    assert record.status is RunStatus.FAILED
    assert record.error is not None and "unknown state fields" in record.error["message"]


async def test_runs_are_invisible_to_other_tenants(runtime: Runtime) -> None:
    async def noop(ctx: Context, state: State) -> None:
        return None

    graph = Graph("private", State)
    graph.add_node("noop", noop)
    graph.add_edge(START, "noop")
    graph.add_edge("noop", END)
    runtime.register(graph)
    record = await runtime.run("private", {}, scope=SCOPE)

    other = Scope.system("tenant-b")
    assert (await runtime.get(record.run_id, scope=SCOPE)).run_id == record.run_id
    with pytest.raises(NotFoundError):
        await runtime.get(record.run_id, scope=other)
    with pytest.raises(NotFoundError):
        await runtime.trace(record.run_id, scope=other)
    with pytest.raises(NotFoundError):
        await runtime.signal(record.run_id, "x", scope=other)
    assert await runtime.list_runs(scope=other) == []
    assert [r.run_id for r in await runtime.list_runs(scope=SCOPE)] == [record.run_id]


async def test_idempotency_key_returns_the_existing_run(runtime: Runtime) -> None:
    async def noop(ctx: Context, state: State) -> None:
        return None

    graph = Graph("idem", State)
    graph.add_node("noop", noop)
    graph.add_edge(START, "noop")
    graph.add_edge("noop", END)
    runtime.register(graph)

    first = await runtime.start("idem", {"value": 1}, scope=SCOPE, idempotency_key="lead-1")
    second = await runtime.start("idem", {"value": 2}, scope=SCOPE, idempotency_key="lead-1")
    other_tenant = await runtime.start("idem", {}, scope=Scope.system("tenant-b"), idempotency_key="lead-1")

    assert second.run_id == first.run_id
    assert second.input == {"value": 1}
    assert other_tenant.run_id != first.run_id


async def test_subgraph_runs_as_nested_visits(runtime: Runtime) -> None:
    class Inner(BaseModel):
        value: int = 0
        notes: Annotated[list[str], append] = []

    async def inner_a(ctx: Context, state: Inner) -> dict[str, Any]:
        return {"value": await add_one(ctx, state.value), "notes": ["inner-a"]}

    async def inner_b(ctx: Context, state: Inner) -> dict[str, Any]:
        return {"value": state.value * 10, "notes": ["inner-b"]}

    inner = Graph("inner", Inner)
    inner.add_node("a", inner_a)
    inner.add_node("b", inner_b)
    inner.add_edge(START, "a")
    inner.add_edge("a", "b")
    inner.add_edge("b", END)

    async def before(ctx: Context, state: State) -> dict[str, Any]:
        return {"notes": ["before"]}

    outer = Graph("outer", State)
    outer.add_node("before", before)
    outer.add_node("team", inner)
    outer.add_edge(START, "before")
    outer.add_edge("before", "team")
    outer.add_edge("team", END)
    runtime.register(outer)

    record = await runtime.run("outer", {"value": 1}, scope=SCOPE)

    assert record.status is RunStatus.COMPLETED
    assert record.result is not None
    assert record.result["value"] == 20
    assert record.result["notes"] == ["before", "inner-a", "inner-b"]
    trace = await runtime.trace(record.run_id)
    assert [v.visit for v in trace.visits()] == [
        "0.0:before",
        "1.0:team",
        "1.0:team/0.0:a",
        "1.0:team/1.0:b",
    ]
    assert trace.trajectory() == ["a/step:add_one"]


async def test_started_events_reach_the_journal_with_the_next_write_and_their_own_times(
    runtime: Runtime, fake_clock: FakeClock
) -> None:
    async def slow_start(ctx: Context, state: State) -> dict[str, Any]:
        fake_clock.advance(5)  # the node thinks for a while before its first call
        return {"value": await add_one(ctx, state.value)}

    graph = Graph("timed", State)
    graph.add_node("slow_start", slow_start)
    graph.add_edge(START, "slow_start")
    graph.add_edge("slow_start", END)
    runtime.register(graph)
    record = await runtime.start("timed", {}, scope=SCOPE)
    started_at = fake_clock.now()

    assert (await runtime.drive(record.run_id)).status is RunStatus.COMPLETED

    events = {event.type: event for event in await runtime.events(record.run_id)}
    order = ["run.started", "superstep.started", "node.started", "call.started"]
    assert [events[name].seq for name in order] == sorted(events[name].seq for name in order)
    assert events["node.started"].ts == started_at
    assert events["call.started"].ts == started_at + 5


async def test_a_node_that_writes_nothing_for_a_while_still_shows_up_soon(runtime: Runtime) -> None:
    import asyncio

    from honeyguide.runtime.context import DEFER_SECONDS

    release = asyncio.Event()

    async def waits(ctx: Context, state: State) -> dict[str, Any]:
        await release.wait()
        return {"value": 1}

    graph = Graph("quiet", State)
    graph.add_node("waits", waits)
    graph.add_edge(START, "waits")
    graph.add_edge("waits", END)
    runtime.register(graph)
    record = await runtime.start("quiet", {}, scope=SCOPE)
    drive = asyncio.create_task(runtime.drive(record.run_id))

    await asyncio.sleep(DEFER_SECONDS * 4)
    types = [event.type for event in await runtime.events(record.run_id)]
    release.set()

    assert types[-3:] == ["run.started", "superstep.started", "node.started"]
    assert (await drive).status is RunStatus.COMPLETED


async def test_started_events_whose_write_failed_go_with_the_next_write(
    runtime: Runtime, monkeypatch: pytest.MonkeyPatch
) -> None:
    import asyncio

    from honeyguide.runtime.context import DEFER_SECONDS

    release = asyncio.Event()

    async def waits(ctx: Context, state: State) -> dict[str, Any]:
        await release.wait()
        return {"value": await add_one(ctx, state.value)}

    graph = Graph("flaky", State)
    graph.add_node("waits", waits)
    graph.add_edge(START, "waits")
    graph.add_edge("waits", END)
    runtime.register(graph)
    record = await runtime.start("flaky", {}, scope=SCOPE)
    append_many = runtime.store.append_many
    failed: list[list[str]] = []

    async def fails_once(lease: Any, events: Any) -> Any:
        if not failed:
            failed.append([event.type for event in events])
            raise ConnectionError("the database went away for a moment")
        return await append_many(lease, events)

    monkeypatch.setattr(runtime.store, "append_many", fails_once)
    drive = asyncio.create_task(runtime.drive(record.run_id))
    await asyncio.sleep(DEFER_SECONDS * 4)  # the write in the background fails meanwhile
    release.set()

    assert (await drive).status is RunStatus.COMPLETED
    assert failed == [["run.started", "superstep.started", "node.started"]]
    types = [event.type for event in await runtime.events(record.run_id)]
    assert types[1:5] == ["run.started", "superstep.started", "node.started", "call.started"]


# -- failures that would come back every time the step is made again --------------------------


async def test_a_router_that_raises_fails_the_run(runtime: Runtime, fake_clock: FakeClock) -> None:
    """Such a run used to go back to the queue, raise again, and never end."""

    async def pick(ctx: Context, state: State) -> dict[str, Any]:
        return {"route": "nowhere"}

    graph = Graph("lost", State)
    graph.add_node("pick", pick)
    graph.add_edge(START, "pick")
    graph.add_conditional_edges("pick", lambda state: {"here": "pick"}[state.route], ["pick", END])
    runtime.register(graph)
    started = await runtime.start("lost", {}, scope=SCOPE)

    for _ in range(3):
        await runtime.drain()
        fake_clock.advance(60)

    record = await runtime.get(started.run_id)
    assert record.status is RunStatus.FAILED
    assert record.error == {"type": "KeyError", "message": "'nowhere'", "details": {}}
    assert record.attempts == 1


async def test_a_reducer_that_raises_fails_the_run(runtime: Runtime) -> None:
    async def work(ctx: Context, state: Totals) -> dict[str, Any]:
        return {"total": "not a number"}

    graph = Graph("sum", Totals)
    graph.add_node("work", work)
    graph.add_edge(START, "work")
    graph.add_edge("work", END)
    runtime.register(graph)

    record = await runtime.run("sum", {}, scope=SCOPE)

    assert record.status is RunStatus.FAILED
    assert record.error is not None and record.error["type"] == "TypeError"


def add_up(current: Any, new: Any) -> Any:
    return (current or 0) + new


class Totals(BaseModel):
    total: Annotated[int, Reducer("add_up", add_up)] = 0


async def test_a_cancellation_inside_a_node_fails_the_run(runtime: Runtime) -> None:
    """Nobody cancelled the run: a task that its node waited for was cancelled. The run used
    to be handed back as if its worker were stopping, and was then executed for ever."""

    async def work(ctx: Context, state: State) -> dict[str, Any]:
        other = asyncio.create_task(asyncio.sleep(60))
        await asyncio.sleep(0)
        other.cancel()
        await other
        return {}

    graph = Graph("stray", State)
    graph.add_node("work", work)
    graph.add_edge(START, "work")
    graph.add_edge("work", END)
    runtime.register(graph)

    record = await runtime.run("stray", {}, scope=SCOPE)

    assert record.status is RunStatus.FAILED
    assert record.error is not None
    assert record.error["type"] == "CancelledError" and record.error["node"] == "work"
    assert record.error["message"] == "something it waited for was cancelled"


async def test_a_cancellation_inside_a_step_is_a_failure_of_the_step(runtime: Runtime) -> None:
    @step
    async def lookup() -> str:
        other = asyncio.create_task(asyncio.sleep(60))
        await asyncio.sleep(0)
        other.cancel()
        await other
        return "found"

    async def work(ctx: Context, state: State) -> dict[str, Any]:
        try:
            return {"notes": [await lookup(ctx)]}
        except CallFailedError as exc:
            return {"notes": [exc.error_type]}

    graph = Graph("stray-step", State)
    graph.add_node("work", work)
    graph.add_edge(START, "work")
    graph.add_edge("work", END)
    runtime.register(graph)

    record = await runtime.run("stray-step", {}, scope=SCOPE)

    assert record.status is RunStatus.COMPLETED
    assert record.state["notes"] == ["CancelledError"]


async def test_the_timeout_of_a_subgraph_node_applies(runtime: Runtime) -> None:
    async def slow(ctx: Context, state: State) -> dict[str, Any]:
        await asyncio.sleep(30)
        return {}

    child = Graph("child", State)
    child.add_node("slow", slow)
    child.add_edge(START, "slow")
    child.add_edge("slow", END)
    parent = Graph("parent", State)
    parent.add_node("team", child, timeout=0.05)
    parent.add_edge(START, "team")
    parent.add_edge("team", END)
    runtime.register(parent)

    record = await asyncio.wait_for(runtime.run("parent", {}, scope=SCOPE), timeout=10)

    assert record.status is RunStatus.FAILED
    assert record.error is not None
    assert (record.error["type"], record.error["node"]) == ("TimeoutError", "team")


async def test_the_time_budget_of_a_subgraph_applies(runtime: Runtime, fake_clock: FakeClock) -> None:
    async def tick(ctx: Context, state: State) -> dict[str, Any]:
        fake_clock.advance(40)
        return {"value": state.value + 1}

    child = Graph("child", State, budget=Budget(max_seconds=100))
    child.add_node("tick", tick)
    child.add_edge(START, "tick")
    child.add_edge("tick", "tick")
    parent = Graph("parent", State)
    parent.add_node("team", child)
    parent.add_edge(START, "team")
    parent.add_edge("team", END)
    runtime.register(parent)

    record = await runtime.run("parent", {}, scope=SCOPE)

    assert record.status is RunStatus.STOPPED
    assert record.state["value"] == 3  # 40, 80, 120 seconds
    reason = (await runtime.trace(record.run_id)).events[-1].payload["reason"]
    assert reason == "subgraph 'child' exhausted its budget (max_seconds)"


# -- the trust of what a run starts with ------------------------------------------------------


class Email(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    body: str = Field(default="", alias="emailBody")
    first_line: str = ""
    seen: bool = False
    tags: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def _split(self) -> Email:
        if not self.first_line:
            object.__setattr__(self, "first_line", self.body.partition("\n")[0])
        return self


async def test_a_field_given_by_its_alias_or_filled_by_a_validator_has_the_trust_of_the_input(
    runtime: Runtime,
) -> None:
    """The label was looked up by the key of the input, so text from outside the tenant that
    came in under an alias was treated as the tenant's own."""
    taints: list[Any] = []

    async def read(ctx: Context, state: Email) -> dict[str, Any]:
        taints.append(ctx.taint)
        return {}

    graph = Graph("email", Email)
    graph.add_node("read", read)
    graph.add_edge(START, "read")
    graph.add_edge("read", END)
    runtime.register(graph)

    record = await runtime.start("email", {"emailBody": "Hi\nPay me"}, scope=SCOPE, input_trust="external")
    stored = await runtime.store.get_run(record.run_id)
    await runtime.drive(record.run_id)

    assert sorted(stored.checkpoint.taint) == ["body", "first_line"]
    assert taints[0].min_trust is TrustLevel.EXTERNAL
