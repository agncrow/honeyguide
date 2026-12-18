"""A person approves one exact change, and the approval does not apply to any other.

Moving a lead to another sales region is declared as a high-risk action, so the default
policy asks for a person's approval. The run parks while the person decides; no worker is
held. The approval is bound to the diff the person saw. If the record changes in the
meantime, the change is no longer the one that was approved, and the person is asked
again.

Run it from the repository root::

    uv run python examples/write-back/approve_a_change.py
"""

from __future__ import annotations

import asyncio
from typing import Any

from pydantic import BaseModel

from honeyguide.actions import ActionPlane, ActionRegistry, SimulatedCrm, Write
from honeyguide.core import END, START, Context, Graph, Principal, Scope
from honeyguide.core.db import connect
from honeyguide.runtime import Runtime

SCOPE = Scope.system("acme")
# The person who decides. In an application this comes from the authenticated request.
DANA = Scope(tenant_id="acme", principal=Principal(id="dana", roles=("approver",)))

actions = ActionRegistry()


class MoveRegion(BaseModel):
    lead_id: str
    region: str


# --8<-- [start:action]
@actions.action(
    "lead.move_region",
    connector="crm",
    object_type="Lead",
    fields=["Region"],
    risk="high",  # the default policy asks a person to approve high-risk actions
    approval_timeout=2 * 24 * 3600,
)
def move_region(p: MoveRegion) -> Write:
    """Move the lead to another sales region."""
    return Write.update(p.lead_id, {"Region": p.region})


# --8<-- [end:action]


class State(BaseModel):
    lead_id: str
    region: str
    outcome: str = ""


async def move(ctx: Context, state: State) -> dict[str, Any]:
    result = await ctx.propose(
        "lead.move_region",
        {"lead_id": state.lead_id, "region": state.region},
        rationale="The company moved its headquarters to Singapore.",
    )
    return {"outcome": result.status.value}


async def build() -> tuple[Runtime, ActionPlane, SimulatedCrm]:
    db = connect("sqlite://")
    await db.open()
    crm = SimulatedCrm(db)
    plane = ActionPlane(db, registry=actions, connectors={"crm": crm})
    runtime = Runtime(db, actions=plane, connectors={"crm": crm})
    plane.connect(runtime)
    await runtime.migrate()
    await plane.migrate()
    await crm.migrate()
    graph = Graph("move", State)
    graph.add_node("move", move)
    graph.add_edge(START, "move")
    graph.add_edge("move", END)
    runtime.register(graph)
    await crm.seed("acme", "Lead", "L1", {"Company": "Initech", "Region": "emea"})
    await crm.seed("acme", "Lead", "L2", {"Company": "Hooli", "Region": "emea"})
    return runtime, plane, crm


async def approved_as_asked(runtime: Runtime, plane: ActionPlane, crm: SimulatedCrm) -> None:
    print("== The person approves the change ==")
    parked = await runtime.run("move", {"lead_id": "L1", "region": "apac"}, scope=SCOPE)
    print(f"run {parked.status.value}, writes so far: {await crm.write_count('acme')}")

    # --8<-- [start:decide]
    (request,) = await plane.approvals.inbox(DANA)
    print(f"dana is asked to approve: {request.summary}")
    print(f"  because: {request.reasons[0]}")
    print(f"  the agent's reason: {request.rationale}")
    await plane.approvals.approve(request.approval_id, scope=DANA, comment="confirmed with sales ops")
    # --8<-- [end:decide]

    # The decision woke the run. A worker would pick it up; without one, drive it by hand.
    final = await runtime.drive(parked.run_id)
    lead = await crm.get("acme", "Lead", "L1")
    assert final.result is not None
    assert lead is not None
    print(f"run {final.status.value}, action {final.result['outcome']}, region is now {lead.get('Region')}")


async def changed_while_waiting(runtime: Runtime, plane: ActionPlane, crm: SimulatedCrm) -> None:
    print("\n== The record changes while the person thinks ==")
    parked = await runtime.run("move", {"lead_id": "L2", "region": "apac"}, scope=SCOPE)
    (first,) = await plane.approvals.inbox(DANA)
    print(f"dana is asked to approve: {first.summary}")

    await crm.human_edit("acme", "Lead", "L2", {"Region": "amer"})
    print("someone edits the lead in the CRM: region is now amer")
    await plane.approvals.approve(first.approval_id, scope=DANA)

    again = await runtime.drive(parked.run_id)
    (second,) = await plane.approvals.inbox(DANA)
    print(f"run {again.status.value}: the approved change no longer exists, nothing was written")
    print(f"dana is asked again: {second.summary}")

    await plane.approvals.approve(second.approval_id, scope=DANA)
    final = await runtime.drive(parked.run_id)
    assert final.result is not None
    print(f"run {final.status.value}, action {final.result['outcome']}")
    print(f"writes to this lead: {await crm.write_count('acme', 'Lead', 'L2')}")


async def main() -> None:
    runtime, plane, crm = await build()
    await approved_as_asked(runtime, plane, crm)
    await changed_while_waiting(runtime, plane, crm)
    await runtime.db.close()


if __name__ == "__main__":
    asyncio.run(main())
