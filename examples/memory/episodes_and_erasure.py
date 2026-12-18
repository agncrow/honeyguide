"""Remember what past runs did, and forget what you are asked to forget.

A finished run becomes an episode: a short text built from the journal by plain code, so
it says exactly what happened. Later runs can search episodes like any other memory.

Memory also has to let go. An item can carry the person it is about, and one call erases
everything stored about that person. Items can have a time to live per layer, and expired
items are deleted by a housekeeping call.

The clock in this script is a fake one, so ninety days pass in no time.

Run it from the repository root::

    uv run python examples/memory/episodes_and_erasure.py
"""

from __future__ import annotations

import asyncio
from typing import Any

from pydantic import BaseModel

from honeyguide.actions import ActionPlane, ActionRegistry, Check, SimulatedCrm, Write
from honeyguide.context import Memory, MemorySettings
from honeyguide.core import END, START, Context, ContextQuery, Graph, MemoryLayer, Principal, Scope
from honeyguide.core.clock import FakeClock
from honeyguide.core.db import connect
from honeyguide.runtime import Runtime

SCOPE = Scope.system("acme")
ADMIN = Scope(tenant_id="acme", principal=Principal(id="morgan", roles=["memory_admin"]))
DAY = 86_400.0

actions = ActionRegistry()


class AssignOwner(BaseModel):
    lead_id: str
    owner_id: str


@actions.action("lead.assign_owner", connector="crm", object_type="Lead", fields=["OwnerId"])
def assign_owner(p: AssignOwner) -> Write:
    """Assign the lead to a sales rep."""
    return Write.update(p.lead_id, {"OwnerId": p.owner_id})


@assign_owner.invariant
async def owner_is_active(check: Check[AssignOwner]) -> str | None:
    owner = await check.read("User", check.params.owner_id)
    if owner is None or not owner.get("IsActive"):
        return "the new owner must be an active user"
    return None


class State(BaseModel):
    lead_id: str
    owner_id: str
    outcome: str = ""


async def assign(ctx: Context, state: State) -> dict[str, Any]:
    result = await ctx.propose("lead.assign_owner", {"lead_id": state.lead_id, "owner_id": state.owner_id})
    return {"outcome": result.status.value}


async def build(clock: FakeClock) -> tuple[Runtime, Memory]:
    db = connect("sqlite://")
    await db.open()
    crm = SimulatedCrm(db, clock=clock)
    plane = ActionPlane(db, registry=actions, connectors={"crm": crm}, clock=clock)
    # --8<-- [start:retention]
    memory = Memory(
        db,
        clock=clock,
        settings=MemorySettings(retention={MemoryLayer.EPISODIC: 90 * DAY}),
    )
    # --8<-- [end:retention]
    runtime = Runtime(db, clock=clock, actions=plane, memory=memory, connectors={"crm": crm})
    plane.connect(runtime)
    await runtime.migrate()
    await plane.migrate()
    await crm.migrate()
    await memory.migrate()
    graph = Graph("assign", State)
    graph.add_node("assign", assign)
    graph.add_edge(START, "assign")
    graph.add_edge("assign", END)
    runtime.register(graph)
    await crm.seed_many(
        "acme",
        "User",
        {"u2": {"Name": "Grace", "IsActive": True}, "u7": {"Name": "Linus", "IsActive": False}},
    )
    await crm.seed("acme", "Lead", "L1", {"Company": "Initech", "OwnerId": None})
    await crm.seed("acme", "Lead", "L2", {"Company": "Hooli", "OwnerId": None})
    return runtime, memory


async def main() -> None:
    clock = FakeClock()
    runtime, memory = await build(clock)

    print("== Two runs, recorded as episodes ==")
    for lead_id, owner_id in (("L1", "u2"), ("L2", "u7")):
        run = await runtime.run("assign", {"lead_id": lead_id, "owner_id": owner_id}, scope=SCOPE)
        # --8<-- [start:record]
        trace = await runtime.trace(run.run_id)
        await memory.record_episode(trace)
        await memory.record_episode(trace)  # recording a run again stores nothing new
        # --8<-- [end:record]
    episodes = await memory.list_items(scope=ADMIN, layer=MemoryLayer.EPISODIC)
    print(f"episodes stored: {len(episodes)}")

    # --8<-- [start:recall]
    recall = await memory.assemble(
        ContextQuery(
            text="who was lead L2 assigned to, and did it work?", layers=(MemoryLayer.EPISODIC,), top_k=1
        ),
        scope=SCOPE,
    )
    # --8<-- [end:recall]
    print("\na later run asks what happened to lead L2 and gets:")
    for line in recall.items[0].content.splitlines():
        if not line.startswith(("Started", "Input", "Result")):
            print(f"  {line}")

    completed = await memory.assemble(
        ContextQuery(layers=(MemoryLayer.EPISODIC,), filters={"workflow": "assign", "status": "completed"}),
        scope=SCOPE,
    )
    print(f"episodes of the workflow 'assign' that completed: {len(completed.items)}")

    print("\n== Everything about one person ==")
    # --8<-- [start:subject]
    await memory.ingest(
        "Dana Scully is the buyer at Initech. She prefers a call after four.",
        scope=SCOPE,
        trust="tenant_verified",
        source="note:dana-1",
        subject_id="contact:dana",
    )
    # --8<-- [end:subject]
    await memory.ingest(
        "Dana Scully asked for the security questionnaire.",
        scope=SCOPE,
        trust="tenant_verified",
        layer=MemoryLayer.PRECOMPUTED,
        key="contact-summary:dana",
        source="note:dana-2",
        subject_id="contact:dana",
    )
    await memory.ingest(
        "Lee Adama is the buyer at Hooli.",
        scope=SCOPE,
        trust="tenant_verified",
        source="note:lee-1",
        subject_id="contact:lee",
    )
    buyers = ContextQuery(text="buyer Dana Scully Lee Adama")
    print(f"before: {sorted((await memory.assemble(buyers, scope=SCOPE)).citations())}")
    # --8<-- [start:erase]
    report = await memory.erase_subject("contact:dana", scope=ADMIN, reason="erasure request 2026-118")
    # --8<-- [end:erase]
    print(f"erased {report.items} items and {report.chunks} chunks, asked for by {report.requested_by}")
    print(f"after: {sorted((await memory.assemble(buyers, scope=SCOPE)).citations())}")
    (logged,) = await memory.erasures(scope=ADMIN)
    print(f"the log keeps the reason ({logged.reason!r}) and a hash of the subject, not the subject:")
    print(f"  'dana' in the log entry: {'dana' in logged.model_dump_json()}")

    print("\n== Ninety days later ==")
    clock.advance(91 * DAY)
    still = await memory.assemble(ContextQuery(layers=(MemoryLayer.EPISODIC,)), scope=SCOPE)
    print(f"episodes a run can still retrieve: {len(still.items)}")
    # --8<-- [start:purge]
    removed = await memory.purge_expired(scope=ADMIN)
    # --8<-- [end:purge]
    print(f"expired items deleted by housekeeping: {removed}")
    print(f"items left in memory: {[item.source for item in await memory.list_items(scope=ADMIN)]}")

    # --8<-- [start:forget]
    (note,) = await memory.list_items(scope=ADMIN)
    await memory.forget(note.id, scope=ADMIN, reason="no longer a customer")
    # --8<-- [end:forget]
    print(f"after forgetting the last note: {len(await memory.list_items(scope=ADMIN))} items")

    await runtime.db.close()


if __name__ == "__main__":
    asyncio.run(main())
