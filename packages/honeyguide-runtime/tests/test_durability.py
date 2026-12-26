"""Crash and resume: finished work is never repeated, interrupted work is."""

from __future__ import annotations

import asyncio
import json
from typing import Annotated, Any

import pytest
from pydantic import BaseModel

from honeyguide.core import (
    END,
    START,
    Context,
    Graph,
    RetryPolicy,
    RunStatus,
    Scope,
    append,
    step,
)
from honeyguide.core.clock import FakeClock
from honeyguide.core.errors import CallFailedError, PermanentError, TransientError
from honeyguide.runtime import Runtime
from honeyguide.runtime.testing import SimulatedCrash, crash_at, resume_after_crash

SCOPE = Scope.system("tenant-a")


class State(BaseModel):
    total: int = 0
    notes: Annotated[list[str], append] = []


class Counter:
    def __init__(self) -> None:
        self.calls: dict[str, int] = {}

    def hit(self, name: str) -> int:
        self.calls[name] = self.calls.get(name, 0) + 1
        return self.calls[name]


def pipeline(counter: Counter, name: str = "pipeline") -> Graph[State]:
    @step
    async def fetch(n: int) -> int:
        counter.hit("fetch")
        return n + 1

    @step
    async def enrich(n: int) -> int:
        counter.hit("enrich")
        return n * 2

    @step
    async def score(n: int) -> int:
        counter.hit("score")
        return n + 100

    async def work(ctx: Context, state: State) -> dict[str, Any]:
        a = await fetch(ctx, state.total)
        b = await enrich(ctx, a)
        c = await score(ctx, b)
        return {"total": c, "notes": ["work"]}

    async def wrap_up(ctx: Context, state: State) -> dict[str, Any]:
        counter.hit("wrap_up")
        return {"notes": ["done"]}

    graph = Graph(name, State)
    graph.add_node("work", work)
    graph.add_node("wrap_up", wrap_up)
    graph.add_edge(START, "work")
    graph.add_edge("work", "wrap_up")
    graph.add_edge("wrap_up", END)
    return graph


async def test_crash_after_a_call_was_journaled_does_not_repeat_it(runtime: Runtime) -> None:
    counter = Counter()
    runtime.register(pipeline(counter))
    record = await runtime.start("pipeline", {"total": 1}, scope=SCOPE)

    crash_at("runtime.after_call_completed", on_hit=2)  # dies right after "enrich" was journaled
    with pytest.raises(SimulatedCrash):
        await runtime.drive(record.run_id)
    assert (await runtime.get(record.run_id)).status is RunStatus.RUNNING
    assert counter.calls == {"fetch": 1, "enrich": 1}

    final = await resume_after_crash(runtime, record.run_id)

    assert final.status is RunStatus.COMPLETED
    assert final.result == {"total": 104, "notes": ["work", "done"]}
    assert counter.calls == {"fetch": 1, "enrich": 1, "score": 1, "wrap_up": 1}
    assert final.attempts == 2


async def test_crash_before_a_result_was_journaled_repeats_only_that_call(runtime: Runtime) -> None:
    counter = Counter()
    runtime.register(pipeline(counter))
    record = await runtime.start("pipeline", {"total": 1}, scope=SCOPE)

    crash_at("runtime.after_call_executed", on_hit=2)  # "enrich" ran, its result was not recorded
    with pytest.raises(SimulatedCrash):
        await runtime.drive(record.run_id)

    final = await resume_after_crash(runtime, record.run_id)

    assert final.status is RunStatus.COMPLETED
    assert counter.calls == {"fetch": 1, "enrich": 2, "score": 1, "wrap_up": 1}
    trace = await runtime.trace(record.run_id)
    enrich = next(c for c in trace.calls() if c.name == "enrich")
    assert enrich.attempts == 2 and enrich.status == "completed"


async def test_crash_between_node_completion_and_commit_does_not_rerun_the_node(runtime: Runtime) -> None:
    counter = Counter()
    runtime.register(pipeline(counter))
    record = await runtime.start("pipeline", {"total": 1}, scope=SCOPE)

    crash_at("runtime.before_superstep_commit")
    with pytest.raises(SimulatedCrash):
        await runtime.drive(record.run_id)

    final = await resume_after_crash(runtime, record.run_id)

    assert final.status is RunStatus.COMPLETED
    assert counter.calls == {"fetch": 1, "enrich": 1, "score": 1, "wrap_up": 1}
    assert final.result == {"total": 104, "notes": ["work", "done"]}


async def test_run_cannot_be_claimed_while_its_lease_is_alive(runtime: Runtime) -> None:
    counter = Counter()
    runtime.register(pipeline(counter))
    record = await runtime.start("pipeline", {"total": 1}, scope=SCOPE)
    crash_at("runtime.after_call_completed")
    with pytest.raises(SimulatedCrash):
        await runtime.drive(record.run_id)

    # The lease has not expired yet, so nobody may take the run over.
    still = await runtime.drive(record.run_id)
    assert still.status is RunStatus.RUNNING
    assert counter.calls == {"fetch": 1}


async def test_changed_code_under_a_run_in_flight_is_detected(runtime: Runtime) -> None:
    flag = {"changed": False}

    @step
    async def one(n: int) -> int:
        return n + 1

    @step
    async def other(n: int) -> int:
        return n + 2

    async def work(ctx: Context, state: State) -> dict[str, Any]:
        first = await (other if flag["changed"] else one)(ctx, state.total)
        return {"total": await one(ctx, first)}

    graph = Graph("drift", State)
    graph.add_node("work", work)
    graph.add_edge(START, "work")
    graph.add_edge("work", END)
    runtime.register(graph)
    record = await runtime.start("drift", {}, scope=SCOPE)

    crash_at("runtime.after_call_completed")
    with pytest.raises(SimulatedCrash):
        await runtime.drive(record.run_id)
    flag["changed"] = True
    failed = await resume_after_crash(runtime, record.run_id)

    assert failed.status is RunStatus.FAILED
    assert failed.error is not None
    assert failed.error["type"] == "NonDeterminismError"

    # Discarding the half-finished superstep lets the run continue on the new code.
    assert await runtime.retry(record.run_id, discard_in_flight=True)
    final = await runtime.drive(record.run_id)
    assert final.status is RunStatus.COMPLETED
    assert final.result is not None and final.result["total"] == 3


async def test_transient_failures_are_retried_and_recorded(runtime: Runtime) -> None:
    attempts = {"n": 0}

    @step(retry=RetryPolicy(max_attempts=4, initial_delay=0.1, jitter=0))
    async def flaky() -> str:
        attempts["n"] += 1
        if attempts["n"] < 3:
            raise TransientError("try again")
        return "ok"

    async def work(ctx: Context, state: State) -> dict[str, Any]:
        return {"notes": [await flaky(ctx)]}

    graph = Graph("flaky", State)
    graph.add_node("work", work)
    graph.add_edge(START, "work")
    graph.add_edge("work", END)
    runtime.register(graph)

    record = await runtime.run("flaky", {}, scope=SCOPE)

    assert record.status is RunStatus.COMPLETED
    assert attempts["n"] == 3
    trace = await runtime.trace(record.run_id)
    assert len(trace.events_of("call.retry")) == 2
    assert trace.calls()[0].attempts == 3


async def test_long_retry_delay_parks_the_run_instead_of_holding_a_worker(
    runtime: Runtime, fake_clock: FakeClock
) -> None:
    attempts = {"n": 0}

    @step(retry=RetryPolicy(max_attempts=3, initial_delay=120, jitter=0))
    async def throttled() -> str:
        attempts["n"] += 1
        if attempts["n"] == 1:
            raise TransientError("slow down")
        return "ok"

    async def work(ctx: Context, state: State) -> dict[str, Any]:
        return {"notes": [await throttled(ctx)]}

    graph = Graph("throttled", State)
    graph.add_node("work", work)
    graph.add_edge(START, "work")
    graph.add_edge("work", END)
    runtime.register(graph)

    parked = await runtime.run("throttled", {}, scope=SCOPE)
    assert parked.status is RunStatus.WAITING
    assert parked.wake_at == pytest.approx(fake_clock.now() + 120)

    fake_clock.advance(121)
    final = await runtime.drive(parked.run_id)
    assert final.status is RunStatus.COMPLETED
    assert attempts["n"] == 2


async def test_permanent_failure_fails_the_run_and_retry_resumes_it(runtime: Runtime) -> None:
    counter = Counter()
    broken = {"on": True}

    @step
    async def prepare() -> int:
        counter.hit("prepare")
        return 5

    @step
    async def publish(n: int) -> int:
        counter.hit("publish")
        if broken["on"]:
            raise PermanentError("target rejected the request")
        return n + 1

    async def work(ctx: Context, state: State) -> dict[str, Any]:
        return {"total": await publish(ctx, await prepare(ctx))}

    graph = Graph("repair", State)
    graph.add_node("work", work)
    graph.add_edge(START, "work")
    graph.add_edge("work", END)
    runtime.register(graph)

    failed = await runtime.run("repair", {}, scope=SCOPE)
    assert failed.status is RunStatus.FAILED
    assert failed.error is not None
    assert failed.error["type"] == "PermanentError"
    assert failed.error["node"] == "work"

    broken["on"] = False
    assert await runtime.retry(failed.run_id)
    final = await runtime.drive(failed.run_id)

    assert final.status is RunStatus.COMPLETED
    assert final.result is not None and final.result["total"] == 6
    assert final.error is None
    assert counter.calls == {"prepare": 1, "publish": 2}


async def test_a_caught_failure_is_replayed_as_the_same_failure(runtime: Runtime) -> None:
    counter = Counter()
    seen_errors: list[str] = []

    @step(retry=RetryPolicy.none())
    async def risky() -> int:
        counter.hit("risky")
        raise ValueError("boom")

    @step
    async def fallback() -> int:
        counter.hit("fallback")
        return 42

    async def work(ctx: Context, state: State) -> dict[str, Any]:
        try:
            value = await risky(ctx)
        except CallFailedError as exc:
            seen_errors.append(exc.error_type)
            value = await fallback(ctx)
        return {"total": value}

    graph = Graph("caught", State)
    graph.add_node("work", work)
    graph.add_edge(START, "work")
    graph.add_edge("work", END)
    runtime.register(graph)
    record = await runtime.start("caught", {}, scope=SCOPE)

    crash_at("runtime.after_call_completed")  # dies right after "fallback" was journaled
    with pytest.raises(SimulatedCrash):
        await runtime.drive(record.run_id)
    final = await resume_after_crash(runtime, record.run_id)

    assert final.status is RunStatus.COMPLETED
    assert final.result is not None and final.result["total"] == 42
    assert counter.calls == {"risky": 1, "fallback": 1}
    assert seen_errors == ["ValueError", "ValueError"]  # the same failure, live and replayed


async def test_non_idempotent_step_in_flight_escalates_instead_of_repeating(runtime: Runtime) -> None:
    counter = Counter()

    @step(idempotent=False)
    async def charge_card() -> str:
        counter.hit("charge")
        return "charged"

    async def work(ctx: Context, state: State) -> dict[str, Any]:
        return {"notes": [await charge_card(ctx)]}

    graph = Graph("charge", State)
    graph.add_node("work", work)
    graph.add_edge(START, "work")
    graph.add_edge("work", END)
    runtime.register(graph)
    record = await runtime.start("charge", {}, scope=SCOPE)

    crash_at("runtime.after_call_executed")
    with pytest.raises(SimulatedCrash):
        await runtime.drive(record.run_id)
    escalated = await resume_after_crash(runtime, record.run_id)

    assert escalated.status is RunStatus.ESCALATED
    assert counter.calls == {"charge": 1}
    assert escalated.error is not None and escalated.error["type"] == "UncertainOutcomeError"

    # An operator checked the target system and decided it is safe to run the step again.
    assert await runtime.retry(record.run_id)
    final = await runtime.drive(record.run_id)
    assert final.status is RunStatus.COMPLETED
    assert counter.calls == {"charge": 2}


async def test_a_call_that_keeps_killing_its_worker_is_failed_for_good(runtime: Runtime) -> None:
    @step
    async def poison() -> int:
        return 1

    async def work(ctx: Context, state: State) -> dict[str, Any]:
        return {"total": await poison(ctx)}

    graph = Graph("poison", State)
    graph.add_node("work", work)
    graph.add_edge(START, "work")
    graph.add_edge("work", END)
    runtime.register(graph)
    record = await runtime.start("poison", {}, scope=SCOPE)

    final = None
    for _ in range(runtime.settings.max_call_restarts + 1):
        crash_at("runtime.after_call_executed")
        try:
            final = await resume_after_crash_armed(runtime, record.run_id)
        except SimulatedCrash:
            continue
        break

    assert final is not None
    assert final.status is RunStatus.FAILED
    assert final.error is not None and final.error["type"] == "WorkerCrashLoop"


async def resume_after_crash_armed(runtime: Runtime, run_id: str) -> Any:
    """Like resume_after_crash, but keeps the armed crash point in place."""
    clock = runtime.clock
    assert isinstance(clock, FakeClock)
    clock.advance(runtime.settings.lease_seconds + 1)
    return await runtime.drive(run_id)


async def test_parallel_branch_that_finished_is_not_rerun_after_a_crash(runtime: Runtime) -> None:
    counter = Counter()

    @step
    async def slow() -> str:
        counter.hit("slow")
        return "slow"

    async def fast(ctx: Context, state: State) -> dict[str, Any]:
        counter.hit("fast")
        return {"notes": ["fast"]}

    async def slow_node(ctx: Context, state: State) -> dict[str, Any]:
        await ctx.now()
        return {"notes": [await slow(ctx)]}

    graph = Graph("branches", State)
    graph.add_node("fast", fast)
    graph.add_node("slow", slow_node)
    graph.add_edge(START, "fast")
    graph.add_edge(START, "slow")
    graph.add_edge("fast", END)
    graph.add_edge("slow", END)
    runtime.register(graph)
    record = await runtime.start("branches", {}, scope=SCOPE)

    crash_at("runtime.after_call_executed", on_hit=2)  # inside "slow", after "fast" completed
    with pytest.raises(SimulatedCrash):
        await runtime.drive(record.run_id)
    assert counter.calls == {"fast": 1, "slow": 1}

    final = await resume_after_crash(runtime, record.run_id)

    assert final.status is RunStatus.COMPLETED
    assert counter.calls == {"fast": 1, "slow": 2}
    assert final.result is not None and sorted(final.result["notes"]) == ["fast", "slow"]


async def test_subgraph_resumes_in_the_middle(runtime: Runtime) -> None:
    counter = Counter()

    @step
    async def bump(n: int) -> int:
        counter.hit(f"bump{n}")
        return n + 1

    async def inner_a(ctx: Context, state: State) -> dict[str, Any]:
        return {"total": await bump(ctx, state.total)}

    async def inner_b(ctx: Context, state: State) -> dict[str, Any]:
        return {"total": await bump(ctx, state.total)}

    inner = Graph("inner", State)
    inner.add_node("a", inner_a)
    inner.add_node("b", inner_b)
    inner.add_edge(START, "a")
    inner.add_edge("a", "b")
    inner.add_edge("b", END)
    outer = Graph("outer_resume", State)
    outer.add_node("team", inner)
    outer.add_edge(START, "team")
    outer.add_edge("team", END)
    runtime.register(outer)
    record = await runtime.start("outer_resume", {"total": 0}, scope=SCOPE)

    crash_at("runtime.after_call_started", on_hit=2)  # inside the second nested node
    with pytest.raises(SimulatedCrash):
        await runtime.drive(record.run_id)
    final = await resume_after_crash(runtime, record.run_id)

    assert final.status is RunStatus.COMPLETED
    assert final.result is not None and final.result["total"] == 2
    assert counter.calls == {"bump0": 1, "bump1": 1}


async def test_deterministic_helpers_survive_re_execution(runtime: Runtime) -> None:
    seen: list[tuple[float, str, float]] = []

    @step
    async def noop() -> int:
        return 1

    async def work(ctx: Context, state: State) -> dict[str, Any]:
        moment = await ctx.now()
        seen.append((ctx.random(), ctx.uuid(), moment))
        await ctx.emit("progress", {"at": "start"})
        await noop(ctx)
        await ctx.emit("progress", {"at": "end"})
        return {"notes": ["ok"]}

    graph = Graph("helpers", State)
    graph.add_node("work", work)
    graph.add_edge(START, "work")
    graph.add_edge("work", END)
    runtime.register(graph)
    record = await runtime.start("helpers", {}, scope=SCOPE)

    crash_at("runtime.after_call_executed", on_hit=2)
    with pytest.raises(SimulatedCrash):
        await runtime.drive(record.run_id)
    final = await resume_after_crash(runtime, record.run_id)

    assert final.status is RunStatus.COMPLETED
    assert len(seen) == 2 and seen[0] == seen[1]
    events = (await runtime.trace(record.run_id)).custom_events("progress")
    assert [e.payload["payload"]["at"] for e in events] == ["start", "end"]


async def test_journal_is_append_only(runtime: Runtime) -> None:
    counter = Counter()
    runtime.register(pipeline(counter, "appendonly"))
    record = await runtime.run("appendonly", {}, scope=SCOPE)

    with pytest.raises(Exception, match="append-only"):
        await runtime.db.execute(
            "UPDATE hg_journal SET type = 'tampered' WHERE run_id = :run_id", {"run_id": record.run_id}
        )


class Rendered(BaseModel):
    data: dict[str, Any] = {}
    text: str = ""


async def test_a_resumed_node_sees_dicts_with_their_keys_in_the_same_order(runtime: Runtime) -> None:
    # Postgres stores state and the journal as jsonb, which puts keys in an order of its
    # own. A node that writes a dict into the input of a call, as a prompt often does,
    # must still make the same call when it is executed again after a crash.
    @step
    async def look_up() -> dict[str, Any]:
        return {"alpha": {"zz": 1, "a": 2}, "zeta": 1}

    @step
    async def send(text: str) -> str:
        return text

    async def load(ctx: Context, state: Rendered) -> dict[str, Any]:
        return {"data": {"zeta": 1, "alpha": 2, "mid": [{"yy": 1, "b": 2}]}}

    async def render(ctx: Context, state: Rendered) -> dict[str, Any]:
        found = await look_up(ctx)
        return {"text": await send(ctx, json.dumps(state.data) + json.dumps(found))}

    graph = Graph("rendered", Rendered)
    graph.add_node("load", load)
    graph.add_node("render", render)
    graph.add_edge(START, "load")
    graph.add_edge("load", "render")
    graph.add_edge("render", END)
    runtime.register(graph)
    record = await runtime.start("rendered", {}, scope=SCOPE)

    crash_at("runtime.after_call_started", on_hit=2)  # "send" is in flight
    with pytest.raises(SimulatedCrash):
        await runtime.drive(record.run_id)
    final = await resume_after_crash(runtime, record.run_id)

    assert final.status is RunStatus.COMPLETED, final.error
    assert final.result is not None
    assert final.result["text"] == (
        '{"alpha": 2, "mid": [{"b": 2, "yy": 1}], "zeta": 1}{"alpha": {"a": 2, "zz": 1}, "zeta": 1}'
    )


def one_node(name: str, node: Any) -> Graph[State]:
    graph = Graph(name, State)
    graph.add_node("work", node)
    graph.add_edge(START, "work")
    graph.add_edge("work", END)
    return graph


async def test_retries_that_wait_are_not_mistaken_for_crashes(
    runtime: Runtime, fake_clock: FakeClock
) -> None:
    """Each wait parks the run, and the call is started again when it wakes. Those starts
    used to count as worker failures, so the sixth attempt was refused as a crash loop."""
    attempts = {"n": 0}

    @step(retry=RetryPolicy(max_attempts=9, initial_delay=60, backoff=1.0, jitter=0))
    async def busy() -> str:
        attempts["n"] += 1
        if attempts["n"] < 8:
            raise TransientError("busy")
        return "ok"

    async def work(ctx: Context, state: State) -> dict[str, Any]:
        return {"notes": [await busy(ctx)]}

    runtime.register(one_node("busy", work))
    record = await runtime.run("busy", {}, scope=SCOPE)
    for _ in range(7):
        assert record.status is RunStatus.WAITING
        fake_clock.advance(61)
        record = await runtime.drive(record.run_id)

    assert record.status is RunStatus.COMPLETED
    assert attempts["n"] == 8
    retries = (await runtime.trace(record.run_id)).events_of("call.retry")
    assert [event.payload["parked"] for event in retries] == [True] * 7


async def test_a_step_that_must_not_be_repeated_can_still_wait_for_its_retry(
    runtime: Runtime, fake_clock: FakeClock
) -> None:
    """Its last attempt ended with an error that allows a retry. Nothing about it is
    uncertain, but the run was escalated as if its worker had died in the middle."""
    attempts = {"n": 0}

    @step(idempotent=False, retry=RetryPolicy(max_attempts=3, initial_delay=60, jitter=0))
    async def charge() -> str:
        attempts["n"] += 1
        if attempts["n"] == 1:
            raise TransientError("refused, try later")
        return "charged"

    async def work(ctx: Context, state: State) -> dict[str, Any]:
        return {"notes": [await charge(ctx)]}

    runtime.register(one_node("charge-later", work))
    parked = await runtime.run("charge-later", {}, scope=SCOPE)
    assert parked.status is RunStatus.WAITING
    fake_clock.advance(61)

    crash_at("runtime.after_call_executed")
    with pytest.raises(SimulatedCrash):
        await runtime.drive(parked.run_id)
    escalated = await resume_after_crash(runtime, parked.run_id)

    assert attempts["n"] == 2
    assert escalated.status is RunStatus.ESCALATED  # this time its worker did die in the middle


async def test_an_operator_s_retry_allows_one_more_attempt_only(runtime: Runtime) -> None:
    """After one retry by an operator, every later crash used to repeat the step unasked."""
    counter = Counter()

    @step(idempotent=False)
    async def charge() -> str:
        counter.hit("charge")
        return "charged"

    async def work(ctx: Context, state: State) -> dict[str, Any]:
        return {"notes": [await charge(ctx)]}

    runtime.register(one_node("charge-once", work))
    record = await runtime.start("charge-once", {}, scope=SCOPE)
    crash_at("runtime.after_call_executed")
    with pytest.raises(SimulatedCrash):
        await runtime.drive(record.run_id)
    assert (await resume_after_crash(runtime, record.run_id)).status is RunStatus.ESCALATED

    assert await runtime.retry(record.run_id)
    crash_at("runtime.after_call_executed")
    with pytest.raises(SimulatedCrash):
        await runtime.drive(record.run_id)
    again = await resume_after_crash(runtime, record.run_id)

    assert again.status is RunStatus.ESCALATED
    assert counter.calls == {"charge": 2}


async def test_a_retry_repeats_the_call_that_stopped_the_node_not_one_it_had_handled(
    runtime: Runtime,
) -> None:
    """The node handles the failure of one call, makes another, and then fails by itself. A
    retry used to repeat the handled call. When that worked now, the node went another way
    than the journal said, and the run failed with a determinism error."""
    broken = {"first": True, "node": True}
    counter = Counter()

    @step(retry=RetryPolicy.none())
    async def first() -> str:
        counter.hit("first")
        if broken["first"]:
            raise ValueError("no")
        return "first"

    @step
    async def second() -> str:
        counter.hit("second")
        return "second"

    @step
    async def third() -> str:
        return "third"

    async def work(ctx: Context, state: State) -> dict[str, Any]:
        try:
            note = await first(ctx)
        except CallFailedError:
            note = await second(ctx)
        if broken["node"]:
            raise RuntimeError("a bug in the node")
        return {"notes": [note, await third(ctx)]}

    runtime.register(one_node("handled", work))
    failed = await runtime.run("handled", {}, scope=SCOPE)
    assert failed.error is not None and failed.error["message"] == "a bug in the node"

    broken.update(first=False, node=False)
    assert await runtime.retry(failed.run_id)
    final = await runtime.drive(failed.run_id)

    assert final.status is RunStatus.COMPLETED
    assert final.state["notes"] == ["second", "third"]
    assert counter.calls == {"first": 1, "second": 1}


async def test_a_retry_repeats_every_call_that_failed_together(runtime: Runtime) -> None:
    broken = {"on": True}
    counter = Counter()

    @step(retry=RetryPolicy.none())
    async def ask(who: str) -> str:
        counter.hit(who)
        await asyncio.sleep(0.02)
        if broken["on"] and who != "c":
            raise ValueError(f"{who} is down")
        return who

    async def work(ctx: Context, state: State) -> dict[str, Any]:
        return {"notes": list(await asyncio.gather(ask(ctx, "a"), ask(ctx, "b"), ask(ctx, "c")))}

    runtime.register(one_node("together", work))
    failed = await runtime.run("together", {}, scope=SCOPE)
    assert failed.status is RunStatus.FAILED

    broken["on"] = False
    assert await runtime.retry(failed.run_id)
    final = await runtime.drive(failed.run_id)

    assert final.status is RunStatus.COMPLETED
    assert final.state["notes"] == ["a", "b", "c"]
    assert counter.calls == {"a": 2, "b": 2, "c": 1}
