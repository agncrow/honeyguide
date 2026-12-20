"""Model hooks in durable runs: what the journal holds, and what a crash or a retry repeats."""

from __future__ import annotations

import json
from typing import Any

import pytest
from pydantic import BaseModel

from honeyguide.core import (
    END,
    START,
    Context,
    Graph,
    Message,
    ModelCall,
    ModelHook,
    ModelRequest,
    ModelResponse,
    RedactPII,
    RunStatus,
    Scope,
)
from honeyguide.core.clock import FakeClock
from honeyguide.core.db import Database
from honeyguide.core.errors import PermanentError
from honeyguide.core.journal import EventType
from honeyguide.core.testing import ScriptedModel
from honeyguide.runtime import Runtime, RuntimeSettings
from honeyguide.runtime.testing import SimulatedCrash, crash_at, resume_after_crash

SCOPE = Scope.system("tenant-a")
EMAIL = "ana@example.com"


class State(BaseModel):
    message: str = f"Mail {EMAIL} about the refund."
    history: list[str] = []
    replies: list[str] = []


async def draft(ctx: Context, state: State) -> dict[str, Any]:
    messages = [Message.user(text) for text in state.history] + [Message.user(state.message)]
    first = await ctx.model(ModelRequest(messages=messages))
    second = await ctx.model(
        ModelRequest(messages=[*messages, Message.assistant(first.content), Message.user("Again.")])
    )
    return {"replies": [first.content, second.content]}


def echo(request: ModelRequest) -> ModelResponse:
    if request.task_type == "summary":
        return ModelResponse(content="a summary")
    return ModelResponse(content=f"You said: {request.messages[-1].content}")


async def build(db: Database, clock: FakeClock, model: ScriptedModel, hooks: list[ModelHook]) -> Runtime:
    runtime = Runtime(
        db,
        clock=clock,
        model=model,
        model_hooks=hooks,
        settings=RuntimeSettings(on_code_change="allow"),
    )
    await runtime.migrate()
    graph = Graph("mail", State)
    graph.add_node("draft", draft)
    graph.add_edge(START, "draft")
    graph.add_edge("draft", END)
    runtime.register(graph)
    return runtime


def events(trace: Any, kind: EventType) -> list[dict[str, Any]]:
    return [event.payload for event in trace.events if event.type == kind.value]


async def test_the_journal_holds_the_placeholders_and_the_state_holds_the_values(
    db: Database, fake_clock: FakeClock
) -> None:
    model = ScriptedModel(echo)
    runtime = await build(db, fake_clock, model, [RedactPII()])

    final = await runtime.run("mail", {}, scope=SCOPE)

    assert final.status is RunStatus.COMPLETED
    assert final.result is not None
    assert final.result["replies"] == [f"You said: Mail {EMAIL} about the refund.", "You said: Again."]
    assert all(EMAIL not in json.dumps(call.model_dump()) for call in model.calls)
    trace = await runtime.trace(final.run_id)
    calls = events(trace, EventType.CALL_STARTED) + events(trace, EventType.CALL_COMPLETED)
    assert len(calls) == 4
    assert all(EMAIL not in json.dumps(call) for call in calls)
    assert events(trace, EventType.CALL_COMPLETED)[0]["output"]["content"] == (
        "You said: Mail [EMAIL_1] about the refund."
    )
    custom = events(trace, EventType.CUSTOM)
    assert [(event["name"], event["payload"]["call"]) for event in custom] == [
        ("model.hooks", 1),
        ("model.hooks", 2),
    ]
    assert custom[0]["payload"]["hooks"][0] == {
        "hook": "redact_pii",
        "stage": "before",
        "changed": True,
        "notes": {"replaced": {"email": 1}},
    }


async def test_a_run_resumed_after_a_crash_sends_nothing_again_and_records_each_call_once(
    db: Database, fake_clock: FakeClock
) -> None:
    model = ScriptedModel(echo)
    runtime = await build(db, fake_clock, model, [RedactPII()])
    record = await runtime.start("mail", {}, scope=SCOPE)

    crash_at("runtime.after_call_completed", on_hit=2)
    with pytest.raises(SimulatedCrash):
        await runtime.drive(record.run_id)
    assert len(model.calls) == 2

    final = await resume_after_crash(runtime, record.run_id)

    assert final.status is RunStatus.COMPLETED
    assert len(model.calls) == 2
    assert final.result is not None
    assert final.result["replies"][0] == f"You said: Mail {EMAIL} about the refund."
    trace = await runtime.trace(record.run_id)
    custom = events(trace, EventType.CUSTOM)
    assert [event["payload"]["call"] for event in custom] == [1, 2]


class Shorten(ModelHook):
    """Sends a summary in place of the earlier messages, asked of a model."""

    name = "shorten"

    async def before(self, call: ModelCall) -> None:
        *earlier, last = call.request.messages
        if not earlier:
            return
        history = "\n".join(message.content for message in earlier)
        summary = await call.ctx.model(ModelRequest(messages=[Message.user(history)], task_type="summary"))
        call.request = call.request.model_copy(
            update={"messages": [Message.user(f"Earlier: {summary.content}"), last]}
        )


@pytest.mark.parametrize("crash_on", [1, 2, 3])
async def test_a_hook_that_asks_a_model_is_journaled_and_a_crash_repeats_none_of_its_calls(
    db: Database, fake_clock: FakeClock, crash_on: int
) -> None:
    model = ScriptedModel(echo)
    runtime = await build(db, fake_clock, model, [RedactPII(), Shorten()])
    record = await runtime.start("mail", {"history": [f"I am {EMAIL}."]}, scope=SCOPE)

    crash_at("runtime.after_call_completed", on_hit=crash_on)
    with pytest.raises(SimulatedCrash):
        await runtime.drive(record.run_id)
    assert len(model.calls) == crash_on

    final = await resume_after_crash(runtime, record.run_id)

    assert final.status is RunStatus.COMPLETED
    assert [call.task_type for call in model.calls] == ["summary", "default", "summary", "default"]
    assert model.calls[0].messages[0].content == "I am [EMAIL_1]."  # redacted before the summary
    assert model.calls[1].messages[0].content == "Earlier: a summary"
    assert final.result is not None
    assert final.result["replies"] == [f"You said: Mail {EMAIL} about the refund.", "You said: Again."]


async def test_a_retried_run_sends_again_only_the_call_that_failed(
    db: Database, fake_clock: FakeClock
) -> None:
    failures = [PermanentError("the provider refused the request")]

    def flaky(request: ModelRequest) -> ModelResponse:
        if request.task_type == "default" and failures:
            raise failures.pop()
        return echo(request)

    model = ScriptedModel(flaky)
    runtime = await build(db, fake_clock, model, [Shorten()])
    record = await runtime.start("mail", {"history": ["Hello."]}, scope=SCOPE)

    failed = await runtime.drive(record.run_id)
    assert failed.status is RunStatus.FAILED
    assert [call.task_type for call in model.calls] == ["summary", "default"]

    assert await runtime.retry(record.run_id)
    final = await runtime.drive(record.run_id)

    assert final.status is RunStatus.COMPLETED
    # The summary was not asked for again; the call that failed was sent again.
    assert [call.task_type for call in model.calls] == ["summary", "default", "default", "summary", "default"]


class Refuse(ModelHook):
    name = "refuse"

    async def before(self, call: ModelCall) -> None:
        raise PermissionError("this request may not leave the building")


async def test_a_hook_that_raises_fails_the_node_and_nothing_is_sent(
    db: Database, fake_clock: FakeClock
) -> None:
    model = ScriptedModel(echo)
    runtime = await build(db, fake_clock, model, [Refuse()])

    final = await runtime.run("mail", {}, scope=SCOPE)

    assert final.status is RunStatus.FAILED
    assert model.calls == []
    trace = await runtime.trace(final.run_id)
    assert events(trace, EventType.CALL_STARTED) == []
