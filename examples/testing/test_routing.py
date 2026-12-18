"""How to test a workflow whose model calls go through the router.

This file is the routing example for the testing guide in the documentation. A small
workflow sorts a support ticket and drafts a reply. The tests script what each model
answers and when it fails, and then check which model the router chose, what a failed
model costs the run, and what happens when a tenant has used up its budget.

``mock_router`` and the ``routing_db`` fixture come from Honeyguide's pytest plugin for
routing, which the repository's ``conftest.py`` enables together with the others::

    pytest_plugins = ["honeyguide.core.testing", "honeyguide.runtime.testing", "honeyguide.routing.testing"]

Run the tests from the repository root::

    uv run pytest examples/testing
"""

from __future__ import annotations

from typing import Any

import pytest
from pydantic import BaseModel

from honeyguide.core import END, START, Context, Graph, Message, ModelRequest, RunStatus, Scope
from honeyguide.core.clock import FakeClock
from honeyguide.core.db import Database
from honeyguide.core.errors import RateLimitedError, TransientError
from honeyguide.core.testing import LocalContext
from honeyguide.routing import (
    DbSpendLedger,
    MockProvider,
    Router,
    RoutingPolicy,
    SpendLimit,
    TenantPolicy,
)
from honeyguide.routing.testing import mock_router
from honeyguide.runtime import Runtime

SCOPE = Scope.system("acme")

# --8<-- [start:workflow]
KIND = {
    "type": "object",
    "properties": {"kind": {"enum": ["billing", "technical", "other"]}},
    "required": ["kind"],
    "additionalProperties": False,
}


class Ticket(BaseModel):
    text: str
    kind: str = ""
    reply: str = ""


async def sort(ctx: Context, state: Ticket) -> dict[str, Any]:
    response = await ctx.model(
        ModelRequest(
            messages=[Message.user(f"What kind of ticket is this? {state.text}")],
            task_type="sort",
            response_schema=KIND,
        )
    )
    return {"kind": response.parsed["kind"]}


async def answer(ctx: Context, state: Ticket) -> dict[str, Any]:
    response = await ctx.model(
        ModelRequest(
            messages=[Message.user(f"Answer this {state.kind} ticket: {state.text}")],
            task_type="answer",
        )
    )
    return {"reply": response.content}


def build_graph() -> Graph[Ticket]:
    graph = Graph("support-desk", Ticket)
    graph.add_node("sort", sort)
    graph.add_node("answer", answer)
    graph.add_edge(START, "sort")
    graph.add_edge("sort", "answer")
    graph.add_edge("answer", END)
    return graph


# --8<-- [end:workflow]


# --8<-- [start:fixtures]
MODELS = [
    {"id": "small", "price": {"input": 0.2, "output": 0.8}, "quality": 0.8},
    {"id": "large", "price": {"input": 4.0, "output": 20.0}, "quality": 0.9},
]


class Desk:
    """A runtime with a router in front of one scripted provider."""

    def __init__(self, runtime: Runtime, router: Router, provider: MockProvider) -> None:
        self.runtime = runtime
        self.router = router
        self.provider = provider


async def build_desk(db: Database, clock: FakeClock, **router_settings: Any) -> Desk:
    router, provider = mock_router(MODELS, clock=clock, **router_settings)
    provider.on("small", reply)
    provider.on("large", reply)
    runtime = Runtime(db, model=router, clock=clock)
    await runtime.migrate()
    runtime.register(build_graph())
    return Desk(runtime, router, provider)


def reply(request: ModelRequest, model: Any) -> Any:
    """What both scripted models answer: a kind for the first node, a text for the second."""
    if request.task_type == "sort":
        return {"kind": "billing"}
    return f"{model.id} says: your invoice was corrected."


@pytest.fixture
async def desk(db: Database, fake_clock: FakeClock) -> Desk:
    return await build_desk(db, fake_clock)


# --8<-- [end:fixtures]


# --8<-- [start:node]
async def test_a_node_gets_the_parsed_answer() -> None:
    router, provider = mock_router(MODELS)
    provider.reply("small", {"kind": "technical"})

    ctx = LocalContext(model=router)
    update = await sort(ctx, Ticket(text="The export button does nothing."))

    assert update == {"kind": "technical"}
    (call,) = provider.calls
    assert call.model == "small"
    assert call.request is not None
    assert call.request.messages[0].content.endswith("The export button does nothing.")


# --8<-- [end:node]


# --8<-- [start:run]
async def test_the_cheaper_model_answers_both_calls(desk: Desk) -> None:
    record = await desk.runtime.run("support-desk", {"text": "I was charged twice."}, scope=SCOPE)

    assert record.status is RunStatus.COMPLETED
    assert record.result is not None
    assert record.result["reply"] == "small says: your invoice was corrected."
    assert desk.provider.calls_to("large") == 0


# --8<-- [end:run]


# --8<-- [start:failure]
async def test_a_model_that_is_down_is_replaced(desk: Desk) -> None:
    desk.provider.fail("small", TransientError("connection reset"), times=None)

    record = await desk.runtime.run("support-desk", {"text": "I was charged twice."}, scope=SCOPE)

    assert record.status is RunStatus.COMPLETED
    assert record.result is not None
    assert record.result["reply"] == "large says: your invoice was corrected."

    trace = await desk.runtime.trace(record.run_id)
    first = trace.model_calls()[0].output
    assert first is not None
    assert [(attempt["model"], attempt["outcome"]) for attempt in first["route"]["attempts"]] == [
        ("small", "error"),
        ("large", "ok"),
    ]


async def test_an_answer_that_does_not_fit_the_schema_goes_to_the_next_model(desk: Desk) -> None:
    desk.provider.reply("small", "It looks like a billing question.")

    record = await desk.runtime.run("support-desk", {"text": "I was charged twice."}, scope=SCOPE)

    assert record.status is RunStatus.COMPLETED
    trace = await desk.runtime.trace(record.run_id)
    first = trace.model_calls()[0].output
    assert first is not None
    assert first["model"] == "large"
    assert first["route"]["attempts"][0]["outcome"] == "invalid_output"


async def test_a_long_rate_limit_parks_the_run(desk: Desk, fake_clock: FakeClock) -> None:
    desk.provider.fail("small", RateLimitedError("slow down", retry_after=60))
    desk.provider.fail("large", RateLimitedError("slow down", retry_after=60))

    parked = await desk.runtime.run("support-desk", {"text": "I was charged twice."}, scope=SCOPE)
    assert parked.status is RunStatus.WAITING

    fake_clock.advance(60)
    done = await desk.runtime.drive(parked.run_id)
    assert done.status is RunStatus.COMPLETED


# --8<-- [end:failure]


# --8<-- [start:budget]
async def test_a_tenant_over_its_budget_stops_the_run(routing_db: Database, fake_clock: FakeClock) -> None:
    policy = RoutingPolicy(tenants={"acme": TenantPolicy(budget=SpendLimit(max_cost_usd=0.01))})
    ledger = DbSpendLedger(routing_db)
    desk = await build_desk(routing_db, fake_clock, policy=policy, ledger=ledger)
    await ledger.record(
        tenant_id="acme",
        workflow="support-desk",
        model="large",
        cost_usd=0.01,
        tokens=900,
        at=fake_clock.now(),
    )

    record = await desk.runtime.run("support-desk", {"text": "I was charged twice."}, scope=SCOPE)

    assert record.status is RunStatus.STOPPED
    assert desk.provider.calls == []


# --8<-- [end:budget]
