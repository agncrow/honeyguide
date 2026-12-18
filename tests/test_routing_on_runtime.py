"""The router as the model gateway of the durable runtime."""

from __future__ import annotations

from typing import Annotated, Any

import httpx
import pytest
from pydantic import BaseModel

from honeyguide.core import (
    END,
    START,
    Agent,
    Budget,
    Graph,
    RunStatus,
    Scope,
    append,
    tool,
)
from honeyguide.core.clock import FakeClock
from honeyguide.core.db import Database
from honeyguide.core.errors import RateLimitedError, TransientError
from honeyguide.core.llm import ModelRequest, ModelResponse, ToolCall
from honeyguide.core.quality import InMemoryQualityStore
from honeyguide.routing import (
    ROUTING_MIGRATIONS,
    DbSpendLedger,
    RemoteGateway,
    RoutingPolicy,
    SpendLimit,
    TaskPolicy,
    TenantPolicy,
    gateway_app,
)
from honeyguide.routing.testing import mock_router
from honeyguide.runtime import Runtime, RuntimeSettings
from honeyguide.runtime.testing import SimulatedCrash, crash_at, resume_after_crash

SCOPE = Scope.system("tenant-a")
SMALL = {"id": "small", "price": {"input": 1.0, "output": 2.0}, "quality": 0.6}
LARGE = {"id": "large", "price": {"input": 10.0, "output": 20.0}, "quality": 0.9}
LOOKUPS: list[str] = []


class State(BaseModel):
    answer: str = ""
    notes: Annotated[list[str], append] = []


@tool
async def headcount(domain: str) -> str:
    """Look up how many people work at a company."""
    LOOKUPS.append(domain)
    return "1200 employees"


def call_headcount(index: int = 1) -> ModelResponse:
    call = ToolCall(id=f"call-{index}", name="headcount", arguments={"domain": "acme.example"})
    return ModelResponse(tool_calls=[call])


def workflow(name: str, agent: Agent) -> Graph[State]:
    graph = Graph(name, State)
    graph.add_node("work", agent)
    graph.add_edge(START, "work")
    graph.add_edge("work", END)
    return graph


async def start(db: Database, clock: FakeClock, gateway: Any, agent: Agent, **settings: Any) -> Runtime:
    runtime = Runtime(
        db,
        model=gateway,
        clock=clock,
        settings=RuntimeSettings(on_code_change="allow", **settings),
        migrations=[ROUTING_MIGRATIONS],
    )
    await runtime.migrate()
    runtime.register(workflow(agent.name, agent))
    return runtime


def researcher(**settings: Any) -> Agent:
    return Agent(
        "researcher",
        instructions="Find the headcount.",
        tools=[headcount],
        task_type="research",
        output_key="answer",
        **settings,
    )


async def test_a_run_stays_on_the_model_that_answered_first(db: Database, fake_clock: FakeClock) -> None:
    LOOKUPS.clear()
    quality = InMemoryQualityStore(fake_clock)
    router, provider = mock_router([SMALL, LARGE], clock=fake_clock, quality=quality)
    provider.reply("small", call_headcount(), "Acme has 1200 employees.")

    async def better_evals_arrive(*_: Any) -> None:
        # While the run is under way, evals come in that favour the other model.
        await quality.record(task_type="research", model="large", passes=50, runs=50)
        await quality.record(task_type="research", model="small", passes=5, runs=50)
        fake_clock.advance(120)

    runtime = await start(db, fake_clock, router, researcher())
    record = await runtime.start("researcher", {}, scope=SCOPE)
    crash_at("runtime.after_call_completed", on_hit=1)  # stop right after the first model call
    with pytest.raises(SimulatedCrash):
        await runtime.drive(record.run_id)
    await better_evals_arrive()
    final = await resume_after_crash(runtime, record.run_id)

    assert final.status is RunStatus.COMPLETED
    assert final.pins == {"model:research": "small"}
    assert [call.model for call in provider.calls] == ["small", "small"], (
        "the first answer was not asked for twice"
    )
    assert LOOKUPS == ["acme.example"]
    trace = await runtime.trace(final.run_id)
    first, second = (call.output for call in trace.model_calls())
    assert (first["model"], first["route"]["pinned"]) == ("small", False)
    assert (second["model"], second["route"]["pinned"]) == ("small", True)
    assert second["route"]["candidates"] == ["small"]
    assert trace.final_state["answer"] == "Acme has 1200 employees."

    # a new run is free to choose again, and now picks the model the evals favour
    provider.reply("large", "Acme has 1200 employees.")
    fresh = await runtime.run("researcher", {}, scope=SCOPE)
    assert fresh.pins == {"model:research": "large"}


async def test_without_pinning_every_call_is_routed_afresh(db: Database, fake_clock: FakeClock) -> None:
    router, provider = mock_router([SMALL, LARGE], clock=fake_clock)

    def small(request: ModelRequest, _: Any) -> ModelResponse:
        if any(message.role == "tool" for message in request.messages):
            raise TransientError("down")
        return call_headcount()

    provider.on("small", small)
    provider.reply("large", "Acme has 1200 employees.")
    runtime = await start(db, fake_clock, router, researcher(), pin_models=False)
    record = await runtime.run("researcher", {}, scope=SCOPE)
    assert record.status is RunStatus.COMPLETED
    assert record.pins == {}
    assert [call.output["model"] for call in (await runtime.trace(record.run_id)).model_calls()] == [
        "small",
        "large",
    ]


async def test_spending_is_recorded_once_per_call_and_counts_against_the_run(
    db: Database, fake_clock: FakeClock
) -> None:
    router, provider = mock_router([SMALL], clock=fake_clock, ledger=DbSpendLedger(db))
    runtime = await start(db, fake_clock, router, researcher())
    provider.reply("small", call_headcount(), "Acme has 1200 employees.")

    record = await runtime.start("researcher", {}, scope=SCOPE)
    crash_at("runtime.after_call_completed", on_hit=1)
    with pytest.raises(SimulatedCrash):
        await runtime.drive(record.run_id)
    final = await resume_after_crash(runtime, record.run_id)

    assert final.status is RunStatus.COMPLETED
    spent = (await router.spend("tenant-a"))["small"]
    assert spent.calls == 2
    assert final.usage.model_calls == 2
    assert final.usage.cost_usd == pytest.approx(spent.cost_usd)
    assert final.usage.tokens == spent.tokens
    workflow_spend = await router.ledger.spent(tenant_id="tenant-a", since=0, workflow="researcher")
    assert workflow_spend.calls == 2


@pytest.mark.parametrize("tokens", [40, 400])
async def test_a_tenant_that_is_out_of_budget_stops_the_run(
    db: Database, fake_clock: FakeClock, tokens: int
) -> None:
    policy = RoutingPolicy(tenants={"tenant-a": TenantPolicy(budget=SpendLimit(max_tokens=tokens))})
    router, provider = mock_router([SMALL], clock=fake_clock, policy=policy)
    provider.on("small", lambda request, _: call_headcount(len(request.messages)))
    runtime = await start(db, fake_clock, router, researcher(max_tokens=1))
    record = await runtime.run("researcher", {}, scope=SCOPE)
    assert record.status is RunStatus.STOPPED, "a budget that ran out stops the run, it does not fail it"
    stopped = (await runtime.trace(record.run_id)).events[-1].payload
    assert stopped["reason"].startswith(
        "budget exhausted in 'work': tenant tenant-a budget does not cover this call"
    )
    assert stopped["error"]["type"] == "BudgetExceededError"
    assert stopped["error"]["details"]["scope"] == "tenant tenant-a"
    assert stopped["error"]["details"]["allowed"] == tokens
    # the small budget does not cover the first call, the larger one runs out after a few
    assert (len(provider.calls) == 0) == (tokens == 40)
    assert len(provider.calls) < 12


async def test_a_rate_limited_model_is_waited_for(db: Database, fake_clock: FakeClock) -> None:
    router, provider = mock_router([SMALL], clock=fake_clock)
    provider.fail("small", RateLimitedError("slow down", retry_after=45.0), times=1)
    provider.reply("small", "Acme has 1200 employees.")
    runtime = await start(db, fake_clock, router, researcher())

    # A wait this long does not hold a worker: the run is parked until the model is free again.
    parked = await runtime.run("researcher", {}, scope=SCOPE)
    assert parked.status is RunStatus.WAITING
    assert parked.wake_at == pytest.approx(fake_clock.now() + 45)
    assert (await runtime.drive(parked.run_id)).status is RunStatus.WAITING
    assert len(provider.calls) == 1

    fake_clock.advance(45)
    final = await runtime.drive(parked.run_id)
    assert final.status is RunStatus.COMPLETED
    assert len(provider.calls) == 2
    trace = await runtime.trace(final.run_id)
    assert trace.model_calls()[0].attempts == 2
    retry = trace.events_of("call.retry")[0].payload
    assert retry["error"]["type"] == "ModelsRateLimitedError"
    assert retry["delay"] == 45


async def test_a_short_rate_limit_is_waited_out_in_place(db: Database, fake_clock: FakeClock) -> None:
    router, provider = mock_router([SMALL, LARGE], clock=fake_clock)
    for model in ("small", "large"):
        provider.fail(model, RateLimitedError("slow down", retry_after=2.0), times=1)
    provider.reply("small", "Acme has 1200 employees.")
    runtime = await start(db, fake_clock, router, researcher())
    before = fake_clock.now()
    record = await runtime.run("researcher", {}, scope=SCOPE)
    assert record.status is RunStatus.COMPLETED
    assert 2 <= fake_clock.now() - before < 10
    first = (await runtime.trace(record.run_id)).events_of("call.retry")[0].payload["error"]
    assert first["type"] == "ModelsRateLimitedError"
    assert first["details"]["retry_after"] == 2


async def test_a_request_no_model_may_serve_fails_without_retries(
    db: Database, fake_clock: FakeClock
) -> None:
    policy = RoutingPolicy(tasks={"research": TaskPolicy(models=("large",))})
    router, provider = mock_router([SMALL], clock=fake_clock, policy=policy)
    runtime = await start(db, fake_clock, router, researcher())
    record = await runtime.run("researcher", {}, scope=SCOPE)
    assert record.status is RunStatus.FAILED
    assert provider.calls == []
    call = (await runtime.trace(record.run_id)).model_calls()[0]
    assert call.attempts == 1
    assert call.error is not None
    assert call.error["type"] == "NoRouteError"


async def test_the_same_workflow_runs_against_a_gateway_service(db: Database, fake_clock: FakeClock) -> None:
    LOOKUPS.clear()
    router, provider = mock_router([SMALL, LARGE], clock=fake_clock)
    provider.reply("small", call_headcount(), "Acme has 1200 employees.")
    client = httpx.AsyncClient(transport=httpx.ASGITransport(app=gateway_app(router, api_keys=["key"])))
    remote = RemoteGateway("http://gateway.test", api_key="key", client=client)

    runtime = await start(db, fake_clock, remote, researcher())
    record = await runtime.run("researcher", {}, scope=SCOPE, budget=Budget(max_model_calls=5))

    assert record.status is RunStatus.COMPLETED
    assert record.pins == {"model:research": "small"}
    assert LOOKUPS == ["acme.example"]
    calls = (await runtime.trace(record.run_id)).model_calls()
    assert [call.output["route"]["pinned"] for call in calls] == [False, True], (
        "the pin travelled to the service"
    )
    assert record.usage.cost_usd == pytest.approx((await router.spend("tenant-a"))["small"].cost_usd)
    assert (await router.ledger.spent(tenant_id="tenant-a", since=0, workflow="researcher")).calls == 2
    await client.aclose()
