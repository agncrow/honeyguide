"""Change a record in a system of record from a workflow, through the action plane.

A workflow node proposes to assign a lead to a sales rep. The action plane checks the
proposal, works out the exact change, asks policy, writes with a version check and an
idempotency key, reads the record back, and records every stage in its ledger.

The system of record here is the simulated CRM that ships with Honeyguide. It lives in the
same SQLite database as the journal, so the script needs no server and no API key.

Run it from the repository root::

    uv run python examples/write-back/first_action.py
"""

from __future__ import annotations

import asyncio
from typing import Any

from pydantic import BaseModel

from honeyguide.actions import ActionPlane, ActionRegistry, Check, SimulatedCrm, Write
from honeyguide.core import END, START, Context, Graph, Scope
from honeyguide.core.db import connect
from honeyguide.runtime import Runtime

SCOPE = Scope.system("acme")

# --8<-- [start:actions]
actions = ActionRegistry()


class AssignOwner(BaseModel):
    lead_id: str
    owner_id: str


@actions.action("lead.assign_owner", connector="crm", object_type="Lead", fields=["OwnerId"], risk="medium")
def assign_owner(p: AssignOwner) -> Write:
    """Assign the lead to a sales rep."""
    return Write.update(p.lead_id, {"OwnerId": p.owner_id})


@assign_owner.invariant
async def owner_is_active(check: Check[AssignOwner]) -> str | None:
    owner = await check.read("User", check.params.owner_id)
    if owner is None or not owner.get("IsActive"):
        return "the new owner must be an active user"
    return None


# --8<-- [end:actions]


# --8<-- [start:node]
class State(BaseModel):
    lead_id: str
    owner_id: str
    outcome: str = ""
    why: list[str] = []


async def assign(ctx: Context, state: State) -> dict[str, Any]:
    result = await ctx.propose(
        "lead.assign_owner",
        {"lead_id": state.lead_id, "owner_id": state.owner_id},
        rationale="Next in the round robin for EMEA.",
    )
    # The node gets a result, never an exception: a refusal is an outcome to route on.
    return {"outcome": result.status.value, "why": result.reasons}


# --8<-- [end:node]


def build_graph() -> Graph[State]:
    graph = Graph("assign", State)
    graph.add_node("assign", assign)
    graph.add_edge(START, "assign")
    graph.add_edge("assign", END)
    return graph


# --8<-- [start:setup]
async def build(database_url: str = "sqlite://") -> tuple[Runtime, ActionPlane, SimulatedCrm]:
    db = connect(database_url)
    await db.open()
    crm = SimulatedCrm(db)  # stands in for your CRM; any Connector works here
    plane = ActionPlane(db, registry=actions, connectors={"crm": crm})
    runtime = Runtime(db, actions=plane, connectors={"crm": crm})
    plane.connect(runtime)  # lets the plane wake a run that waits for an approval
    await runtime.migrate()
    await plane.migrate()
    await crm.migrate()
    runtime.register(build_graph())
    return runtime, plane, crm


# --8<-- [end:setup]


async def main() -> None:
    runtime, plane, crm = await build()
    await crm.seed_many(
        "acme",
        "User",
        {"u1": {"Name": "Ada", "IsActive": True}, "u2": {"Name": "Linus", "IsActive": False}},
    )
    await crm.seed("acme", "Lead", "L1", {"Company": "Initech", "Status": "new", "OwnerId": None})

    run = await runtime.run("assign", {"lead_id": "L1", "owner_id": "u1"}, scope=SCOPE)
    lead = await crm.get("acme", "Lead", "L1")
    assert run.result is not None
    assert lead is not None
    print(f"run {run.status.value}, action {run.result['outcome']}")
    print(f"the lead now belongs to {lead.get('OwnerId')}")

    # --8<-- [start:ledger]
    (action,) = await plane.list_actions(scope=SCOPE)
    assert action.diff is not None
    print(f"what changed: {action.diff.describe()}")
    print(f"why: {action.proposal.rationale}")
    print("stages in the ledger:")
    for event in await plane.history(action.action_id):
        print(f"  {event.stage}")
    # --8<-- [end:ledger]

    again = await runtime.run("assign", {"lead_id": "L1", "owner_id": "u1"}, scope=SCOPE)
    assert again.result is not None
    print(f"\nthe same change again: {again.result['outcome']} {again.result['why']}")

    refused = await runtime.run("assign", {"lead_id": "L1", "owner_id": "u2"}, scope=SCOPE)
    assert refused.result is not None
    print(f"an owner who has left: {refused.result['outcome']} {refused.result['why']}")

    print(f"\nwrites the CRM received: {await crm.write_count('acme')}")
    await runtime.db.close()


if __name__ == "__main__":
    asyncio.run(main())
