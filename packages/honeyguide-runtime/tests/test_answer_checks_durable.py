"""An agent's answer check, journaled like the agent's own calls: a crash repeats none of them."""

from __future__ import annotations

from typing import Any

import pytest
from pydantic import BaseModel

from honeyguide.core import (
    END,
    START,
    Agent,
    Context,
    Graph,
    Message,
    ModelRequest,
    ModelResponse,
    RunStatus,
    Scope,
)
from honeyguide.core.clock import FakeClock
from honeyguide.core.db import Database
from honeyguide.core.journal import EventType
from honeyguide.core.testing import ScriptedModel
from honeyguide.runtime import Runtime, RuntimeSettings
from honeyguide.runtime.testing import SimulatedCrash, crash_at, resume_after_crash

SCOPE = Scope.system("tenant-a")


class State(BaseModel):
    question: str = "Where is order A-100?"
    answer: Any = None


async def honest(ctx: Context, state: State, answer: str) -> str | None:
    verdict = await ctx.model(ModelRequest(messages=[Message.user(answer)], task_type="judge"))
    return None if verdict.content == "yes" else verdict.content


def reply(request: ModelRequest) -> ModelResponse:
    if request.task_type == "judge":
        promised = "tomorrow" in request.messages[-1].content
        return ModelResponse(content="it promises a date" if promised else "yes")
    if sum(1 for m in request.messages if m.role == "user") == 1:
        return ModelResponse(content="It arrives tomorrow.")
    return ModelResponse(content="It is on its way.")


async def test_a_run_resumed_after_a_crash_does_not_ask_the_judge_again(
    db: Database, fake_clock: FakeClock
) -> None:
    model = ScriptedModel(reply)
    runtime = Runtime(db, clock=fake_clock, model=model, settings=RuntimeSettings(on_code_change="allow"))
    await runtime.migrate()
    graph = Graph("desk", State)
    graph.add_node("desk", Agent("desk", instructions="Answer.", output_key="answer", checks=[honest]))
    graph.add_edge(START, "desk")
    graph.add_edge("desk", END)
    runtime.register(graph)
    record = await runtime.start("desk", {}, scope=SCOPE)

    crash_at("runtime.after_call_completed", on_hit=3)  # the answer, the judge's no, the second answer
    with pytest.raises(SimulatedCrash):
        await runtime.drive(record.run_id)
    assert [call.task_type for call in model.calls] == ["default", "judge", "default"]

    final = await resume_after_crash(runtime, record.run_id)

    assert final.status is RunStatus.COMPLETED
    assert final.result is not None and final.result["answer"] == "It is on its way."
    assert [call.task_type for call in model.calls] == ["default", "judge", "default", "judge"]
    trace = await runtime.trace(record.run_id)
    custom = [event.payload for event in trace.events if event.type == EventType.CUSTOM.value]
    assert [(event["name"], event["payload"]["problem"]) for event in custom] == [
        ("agent.check_failed", "it promises a date")
    ]
