"""Use the router as the model gateway of the durable runtime.

``Runtime(db, model=router)`` sends every model call of a workflow through the router.
Three things follow from the two working together:

* a run stays on the model that answered its first call of a task type, so new eval
  scores or a deployment in the middle of a run do not change what the run is made of;
* a tenant that has used up its budget stops the run instead of failing it;
* when every model is rate limited for longer than a moment, the run is parked in the
  database and picked up again when the wait is over.

The provider is a scripted stand-in and the database is in memory.

Run it from the repository root::

    uv run python examples/routing/on_the_runtime.py
"""

from __future__ import annotations

import asyncio
from typing import Any

from pydantic import BaseModel

from honeyguide.core import END, START, Context, DbQualityStore, Graph, Message, ModelRequest, Scope
from honeyguide.core.clock import FakeClock
from honeyguide.core.db import connect
from honeyguide.core.errors import RateLimitedError
from honeyguide.routing import (
    ROUTING_MIGRATIONS,
    DbSpendLedger,
    MockProvider,
    ModelCatalog,
    ModelSpec,
    Pricing,
    Router,
    RoutingPolicy,
    SpendLimit,
    TaskPolicy,
    TenantPolicy,
)
from honeyguide.runtime import Runtime

catalog = ModelCatalog(
    [
        ModelSpec(id="small", provider="mock", price=Pricing(input=0.2, output=0.8), quality=0.80),
        ModelSpec(id="large", provider="mock", price=Pricing(input=4.0, output=20.0), quality=0.93),
    ]
)
policy = RoutingPolicy(
    default=TaskPolicy(expected_output_tokens=50),
    tenants={"initech": TenantPolicy(budget=SpendLimit(max_tokens=100))},
)


# --8<-- [start:workflow]
class Brief(BaseModel):
    account: str
    draft: str = ""
    final: str = ""


async def draft(ctx: Context, state: Brief) -> dict[str, Any]:
    response = await ctx.model(
        ModelRequest(
            messages=[Message.user(f"Draft a renewal brief for {state.account}.")],
            task_type="brief",
        )
    )
    return {"draft": response.content}


async def review(ctx: Context, state: Brief) -> dict[str, Any]:
    await ctx.wait_signal("reviewed")  # the run parks here until a person has looked
    return {}


async def polish(ctx: Context, state: Brief) -> dict[str, Any]:
    response = await ctx.model(
        ModelRequest(
            messages=[Message.user(f"Polish this brief: {state.draft}")],
            task_type="brief",
        )
    )
    return {"final": response.content}


def build_graph() -> Graph[Brief]:
    graph = Graph("renewal_brief", Brief)
    graph.add_node("draft", draft)
    graph.add_node("review", review)
    graph.add_node("polish", polish)
    graph.add_edge(START, "draft")
    graph.add_edge("draft", "review")
    graph.add_edge("review", "polish")
    graph.add_edge("polish", END)
    return graph


# --8<-- [end:workflow]


async def show_calls(runtime: Runtime, run_id: str) -> None:
    trace = await runtime.trace(run_id)
    for call in trace.model_calls():
        answer = call.output or {}
        route = answer["route"]
        print(
            f"  {call.node}: {answer['model']}, pinned: {route['pinned']}, "
            f"candidates: {route['candidates']}, ${answer['cost_usd']:.8f}"
        )


async def main() -> None:
    clock = FakeClock()
    # --8<-- [start:runtime]
    db = connect("sqlite://")
    await db.open()
    provider = MockProvider("mock", clock=clock)
    quality = DbQualityStore(db, clock)
    router = Router(
        catalog,
        [provider],
        policy=policy,
        quality=quality,  # eval scores, shared by every worker
        ledger=DbSpendLedger(db),  # spending, shared by every worker
        clock=clock,
    )
    runtime = Runtime(db, model=router, clock=clock, migrations=[ROUTING_MIGRATIONS])
    await runtime.migrate()
    runtime.register(build_graph())
    # --8<-- [end:runtime]

    # --8<-- [start:pin]
    acme = Scope.system("acme")
    parked = await runtime.run("renewal_brief", {"account": "Globex"}, scope=acme)
    print(f"first run: {parked.status.value}, pins: {parked.pins}")

    # while the run waits for its reviewer, an eval run finds that the large model does better
    await quality.record(task_type="brief", model="large", passes=98, runs=100)
    await quality.record(task_type="brief", model="small", passes=41, runs=100)
    clock.advance(60)

    await runtime.signal(parked.run_id, "reviewed", {})
    first = await runtime.drive(parked.run_id)
    print(f"first run: {first.status.value}")
    await show_calls(runtime, first.run_id)

    second = await runtime.run("renewal_brief", {"account": "Hooli"}, scope=acme)
    print(f"a run started after the eval: pins: {second.pins}")
    await show_calls(runtime, second.run_id)
    # --8<-- [end:pin]

    print()
    # --8<-- [start:budget]
    initech = Scope.system("initech")  # this tenant may use 100 tokens a day
    provider.reply("large", "Vandelay renews in March and has two open escalations. " * 8)
    run = await runtime.run("renewal_brief", {"account": "Vandelay"}, scope=initech)
    print(f"initech: {run.status.value} after the draft")
    await runtime.signal(run.run_id, "reviewed", {})
    run = await runtime.drive(run.run_id)
    print(f"initech: {run.status.value} after the review")
    trace = await runtime.trace(run.run_id)
    print(f"  reason: {trace.events[-1].payload['reason']}")
    print(f"  the draft is kept: {len(trace.final_state['draft'])} characters")
    # --8<-- [end:budget]

    print()
    # --8<-- [start:rate-limit]
    for model in ("small", "large"):
        provider.fail(model, RateLimitedError("slow down", retry_after=45))
    waiting = await runtime.run("renewal_brief", {"account": "Umbrella"}, scope=acme)
    print(f"every model is rate limited: {waiting.status.value}, pins: {waiting.pins}")
    print(f"  the run wakes up in {(waiting.wake_at or 0) - clock.now():.0f} seconds")
    clock.advance(45)
    resumed = await runtime.drive(waiting.run_id)
    print(f"45 seconds later: {resumed.status.value} for {resumed.waiting_on}, pins: {resumed.pins}")
    trace = await runtime.trace(resumed.run_id)
    for event in trace.events_of("call.retry"):
        print(f"  the call was retried after a {event.payload['error']['type']}")
    # --8<-- [end:rate-limit]

    await router.aclose()
    await db.close()


if __name__ == "__main__":
    asyncio.run(main())
