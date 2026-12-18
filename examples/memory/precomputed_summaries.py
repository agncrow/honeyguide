"""Summaries that are computed ahead of time, and never served stale.

An agent that needs "what is going on with this lead" should not rebuild the answer from
twenty records on every call. A small workflow computes the summary when the lead changes
and stores it in the precomputed layer with a time to live. The summary is one ordinary
durable run, so it is computed once per event however often the event is delivered.

Three things keep it fresh: the event that recomputes it, an invalidation the moment its
source changes, and the time to live as the backstop when no event arrives.

The clock in this script is a fake one, so an hour passes in no time.

Run it from the repository root::

    uv run python examples/memory/precomputed_summaries.py
"""

from __future__ import annotations

import asyncio
from typing import Any

from pydantic import BaseModel

from honeyguide.actions import SimulatedCrm
from honeyguide.context import Memory
from honeyguide.core import END, START, Context, ContextQuery, Graph, MemoryLayer, MemoryWrite, Scope
from honeyguide.core.clock import FakeClock
from honeyguide.core.db import connect
from honeyguide.runtime import Runtime

SCOPE = Scope.system("acme")


# --8<-- [start:workflow]
class State(BaseModel):
    lead_id: str
    version: int | None = None


async def summarise(ctx: Context, state: State) -> dict[str, Any]:
    lead = await ctx.lookup("crm", "Lead", state.lead_id, fields=["Company", "Status", "Employees"])
    result = await ctx.remember(
        MemoryWrite(
            layer=MemoryLayer.PRECOMPUTED,
            content=(
                f"{lead.get('Company')} is a lead in status {lead.get('Status')} "
                f"with {lead.get('Employees')} employees."
            ),
            key=f"lead-summary:{state.lead_id}",
            title="Lead summary",
            source=f"crm:Lead/{state.lead_id}",
            ttl_seconds=3600,
        )
    )
    return {"version": result.version}


# --8<-- [end:workflow]


async def build(clock: FakeClock) -> tuple[Runtime, Memory, SimulatedCrm]:
    db = connect("sqlite://")
    await db.open()
    crm = SimulatedCrm(db, clock=clock)
    memory = Memory(db, clock=clock, connectors={"crm": crm})
    runtime = Runtime(db, clock=clock, memory=memory, connectors={"crm": crm})
    await runtime.migrate()
    await crm.migrate()
    await memory.migrate()
    graph = Graph("summarise-lead", State)
    graph.add_node("summarise", summarise)
    graph.add_edge(START, "summarise")
    graph.add_edge("summarise", END)
    runtime.register(graph)
    # --8<-- [start:trigger]
    runtime.on_event("lead.changed", "summarise-lead", input=lambda event: {"lead_id": event["id"]})
    # --8<-- [end:trigger]
    await crm.seed("acme", "Lead", "L1", {"Company": "Initech", "Status": "new", "Employees": 1200})
    return runtime, memory, crm


async def main() -> None:
    clock = FakeClock()
    runtime, memory, crm = await build(clock)
    query = ContextQuery(text="Initech lead status", layers=(MemoryLayer.PRECOMPUTED,))

    async def summary() -> str:
        bundle = await memory.assemble(query, scope=SCOPE)
        if not bundle.items:
            return "(nothing)"
        item = bundle.items[0]
        return f"{item.content} [version {item.metadata['memory']['version']}, from {item.source}]"

    print("== The lead is created, and the webhook is delivered twice ==")
    # --8<-- [start:publish]
    await runtime.publish("lead.changed", {"id": "L1"}, scope=SCOPE, dedupe_key="evt-1")
    await runtime.publish("lead.changed", {"id": "L1"}, scope=SCOPE, dedupe_key="evt-1")
    print(f"runs executed: {await runtime.drain()}")
    # --8<-- [end:publish]
    print(f"summary: {await summary()}")

    print("\n== A person changes the lead ==")
    await crm.human_edit("acme", "Lead", "L1", {"Status": "working"})
    # --8<-- [start:invalidate]
    stale = await memory.invalidate(scope=SCOPE, source="crm:Lead/L1")
    # --8<-- [end:invalidate]
    print(f"summaries marked stale: {stale}")
    print(f"summary before the event is handled: {await summary()}")
    await runtime.publish("lead.changed", {"id": "L1"}, scope=SCOPE, dedupe_key="evt-2")
    await runtime.drain()
    print(f"summary after it: {await summary()}")

    print("\n== An hour passes without an event ==")
    clock.advance(3601)
    print(f"summary: {await summary()}")
    old = await memory.assemble(query.model_copy(update={"include_stale": True}), scope=SCOPE)
    print(f"asking for stale items as well: {old.items[0].content} (stale: {old.items[0].stale})")

    print("\n== A schedule refreshes it every 30 minutes ==")
    # --8<-- [start:schedule]
    await runtime.schedule("refresh-L1", "summarise-lead", scope=SCOPE, input={"lead_id": "L1"}, every=1800)
    # --8<-- [end:schedule]
    clock.advance(1800)
    started = await runtime.tick_schedules()  # a worker does this on its own
    await runtime.drain()
    print(f"runs started by the schedule: {len(started)}")
    print(f"summary: {await summary()}")

    await runtime.db.close()


if __name__ == "__main__":
    asyncio.run(main())
