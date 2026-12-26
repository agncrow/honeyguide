"""Replay: recorded, partial and forked re-execution against a trace."""

from __future__ import annotations

from typing import Annotated, Any

import pytest
from pydantic import BaseModel

from honeyguide.core import (
    END,
    START,
    Agent,
    Context,
    Graph,
    ModelResponse,
    RunStatus,
    Scope,
    Trace,
    append,
    step,
    tool,
)
from honeyguide.core.clock import FakeClock
from honeyguide.core.db import Database
from honeyguide.core.errors import ValidationFailedError
from honeyguide.core.testing import ScriptedModel, tool_call
from honeyguide.runtime import RecordedReplay, Runtime, RuntimeSettings

SCOPE = Scope.system("tenant-a")


class State(BaseModel):
    domain: str = ""
    notes: Annotated[list[str], append] = []
    answer: Any = None


class World:
    """Counts what actually executed, so tests can tell live calls from replayed ones."""

    def __init__(self) -> None:
        self.tool_calls = 0
        self.step_calls = 0
        self.variant = "v1"


def build(world: World, model: ScriptedModel, db: Database, clock: FakeClock) -> Runtime:
    @tool
    async def company_size(domain: str) -> int:
        """Number of employees."""
        world.tool_calls += 1
        return 5200

    @step
    async def normalize(domain: str) -> str:
        world.step_calls += 1
        return domain.strip().lower()

    @step
    async def normalize_v2(domain: str) -> str:
        world.step_calls += 1
        return domain.strip().lower().removeprefix("www.")

    async def prepare(ctx: Context, state: State) -> dict[str, Any]:
        fn = normalize if world.variant == "v1" else normalize_v2
        await ctx.sleep(3600)
        return {"domain": await fn(ctx, state.domain)}

    sizer = Agent("sizer", instructions="Size the company.", tools=[company_size], output_key="answer")
    graph = Graph("sizing", State)
    graph.add_node("prepare", prepare)
    graph.add_node(sizer)
    graph.add_edge(START, "prepare")
    graph.add_edge("prepare", "sizer")
    graph.add_edge("sizer", END)
    runtime = Runtime(db, clock=clock, model=model, settings=RuntimeSettings(on_code_change="allow"))
    runtime.register(graph)
    return runtime


def script() -> list[Any]:
    return [ModelResponse(tool_calls=[tool_call("company_size", {"domain": "acme.example"})]), "large"]


async def record_run(runtime: Runtime, clock: FakeClock) -> Trace:
    await runtime.migrate()
    parked = await runtime.run("sizing", {"domain": " Acme.Example "}, scope=SCOPE)
    assert parked.status is RunStatus.WAITING
    clock.advance(3601)
    final = await runtime.drive(parked.run_id)
    assert final.status is RunStatus.COMPLETED
    return await runtime.trace(final.run_id)


async def test_recorded_replay_makes_no_live_calls_and_matches(db: Database, fake_clock: FakeClock) -> None:
    world = World()
    model = ScriptedModel(script())
    runtime = build(world, model, db, fake_clock)
    original = await record_run(runtime, fake_clock)
    assert (world.tool_calls, world.step_calls, len(model.calls)) == (1, 1, 2)

    replay = RecordedReplay(original)
    record = await runtime.run("sizing", original.run.input, scope=SCOPE, mode="replay", replay=replay)

    assert record.status is RunStatus.COMPLETED  # the one-hour sleep did not have to be waited out
    assert (world.tool_calls, world.step_calls, len(model.calls)) == (1, 1, 2)
    replayed = await runtime.trace(record.run_id)
    assert replayed.fingerprint() == original.fingerprint()
    assert original.first_divergence(replayed) is None
    assert replay.stats.served == len(original.calls())
    assert replay.stats.live == 0 and replay.stats.diverged_at is None
    assert all(c.meta.get("replayed") for c in replayed.calls())
    assert Trace.from_json(original.to_json()).fingerprint() == original.fingerprint()


async def test_only_the_process_that_has_the_recording_executes_a_replay(
    db: Database, fake_clock: FakeClock
) -> None:
    """A worker of the same application claimed the replayed run. It has no recording, so it
    called the model and the tools for real."""
    world = World()
    model = ScriptedModel(script())
    runtime = build(world, model, db, fake_clock)
    original = await record_run(runtime, fake_clock)
    service = build(world, ScriptedModel([]), db, fake_clock)

    replayed = await runtime.start(
        "sizing", original.run.input, scope=SCOPE, mode="replay", replay=RecordedReplay(original)
    )

    assert await service.drain() == 0
    assert await service.worker().run_once() == 0
    assert await runtime.drain() == 1
    assert (await runtime.get(replayed.run_id)).status is RunStatus.COMPLETED
    assert (world.tool_calls, world.step_calls) == (1, 1)
    with pytest.raises(ValidationFailedError, match="needs the recording"):
        await runtime.start("sizing", original.run.input, scope=SCOPE, mode="replay")


async def test_replay_reports_the_exact_call_where_code_diverged(db: Database, fake_clock: FakeClock) -> None:
    world = World()
    runtime = build(world, ScriptedModel(script()), db, fake_clock)
    original = await record_run(runtime, fake_clock)

    world.variant = "v2"  # the code under test now calls a different step
    replay = RecordedReplay(original)
    record = await runtime.run("sizing", original.run.input, scope=SCOPE, mode="replay", replay=replay)

    assert record.status is RunStatus.FAILED
    assert record.error is not None
    assert record.error["type"] == "ReplayDivergenceError"
    assert replay.stats.diverged_at == "0.0:prepare#2"
    assert "normalize_v2" in (replay.stats.divergence or "")


async def test_replay_can_fall_back_to_live_calls_after_divergence(
    db: Database, fake_clock: FakeClock
) -> None:
    world = World()
    model = ScriptedModel(script())
    runtime = build(world, model, db, fake_clock)
    original = await record_run(runtime, fake_clock)

    world.variant = "v2"
    model.push(*script())
    replay = RecordedReplay(original, on_miss="live")
    record = await runtime.run(
        "sizing", {"domain": "www.acme.example"}, scope=SCOPE, mode="replay", replay=replay
    )

    assert record.status is RunStatus.COMPLETED
    assert record.result is not None and record.result["domain"] == "acme.example"
    assert replay.stats.diverged_at == "0.0:prepare#2"
    assert world.step_calls == 2  # the changed step ran for real


async def test_partial_replay_serves_a_prefix_then_goes_live(db: Database, fake_clock: FakeClock) -> None:
    world = World()
    model = ScriptedModel(script())
    runtime = build(world, model, db, fake_clock)
    original = await record_run(runtime, fake_clock)
    ordered = [c.label for c in original.ordered_calls()]
    assert ordered == [
        "prepare/timer:sleep",
        "prepare/step:normalize",
        "sizer/model:default",
        "sizer/tool:company_size",
        "sizer/model:default",
    ]

    model.push("medium")  # only the last model call runs live
    replay = RecordedReplay(original, until=4)
    record = await runtime.run("sizing", original.run.input, scope=SCOPE, mode="replay", replay=replay)

    assert record.status is RunStatus.COMPLETED
    assert record.result is not None and record.result["answer"] == "medium"
    assert (world.tool_calls, world.step_calls, len(model.calls)) == (1, 1, 3)
    assert replay.stats.served == 4 and replay.stats.live == 1


async def test_fork_replaces_one_result_and_runs_live_from_there(db: Database, fake_clock: FakeClock) -> None:
    world = World()
    model = ScriptedModel(script())
    runtime = build(world, model, db, fake_clock)
    original = await record_run(runtime, fake_clock)

    # What if the first model call had answered directly instead of calling the tool?
    forked_answer = ModelResponse(content="tiny", model="scripted-model", provider="scripted")
    replay = RecordedReplay(original, overrides={2: forked_answer})
    record = await runtime.run("sizing", original.run.input, scope=SCOPE, mode="replay", replay=replay)

    assert record.status is RunStatus.COMPLETED
    assert record.result is not None and record.result["answer"] == "tiny"
    assert world.tool_calls == 1 and len(model.calls) == 2  # nothing ran live: the fork ended the loop
    assert replay.stats.overridden == 1
    forked = await runtime.trace(record.run_id)
    divergence = original.first_divergence(forked)
    assert divergence is not None and divergence.index == 2 and divergence.reason == "output"
    with pytest.raises(ValueError):
        RecordedReplay(original, overrides={99: "x"})


async def test_replaying_only_tools_runs_a_new_model_on_the_same_evidence(
    db: Database, fake_clock: FakeClock
) -> None:
    world = World()
    model = ScriptedModel(script())
    runtime = build(world, model, db, fake_clock)
    original = await record_run(runtime, fake_clock)

    model.push(ModelResponse(tool_calls=[tool_call("company_size", {"domain": "acme.example"})]), "huge")
    replay = RecordedReplay(original, kinds={"tool", "step", "timer"}, on_miss="live")
    record = await runtime.run("sizing", original.run.input, scope=SCOPE, mode="replay", replay=replay)

    assert record.status is RunStatus.COMPLETED
    assert record.result is not None and record.result["answer"] == "huge"
    assert world.tool_calls == 1 and world.step_calls == 1  # evidence came from the recording
    assert len(model.calls) == 4  # both model calls ran live
