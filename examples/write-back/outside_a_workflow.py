"""Use governed write-back without the Honeyguide runtime.

The action plane does not need a workflow. Any code that wants to change a system of
record can call ``plane.propose``: a script, a web handler, or an agent built on another
framework. It gets the same validation, policy, approval, ledger and guards.

The script shows an idempotency key that makes a call safe to repeat, policy rules written
in Python, a proposal that says where its data came from, shadow mode, a blast-radius cap
and a kill switch.

Run it from the repository root::

    uv run python examples/write-back/outside_a_workflow.py
"""

from __future__ import annotations

import asyncio

from pydantic import BaseModel

from honeyguide.actions import (
    ActionPlane,
    ActionRegistry,
    BlastRadius,
    PlaneSettings,
    SimulatedCrm,
    Write,
    default_policy,
)
from honeyguide.core import ActionResult, Principal, Provenance, Scope, TrustLevel
from honeyguide.core.db import connect

SCOPE = Scope(tenant_id="acme", principal=Principal(id="routing-service", kind="service"))
DANA = Scope(tenant_id="acme", principal=Principal(id="dana", roles=("sales-ops",)))

actions = ActionRegistry()


class SetRating(BaseModel):
    lead_id: str
    rating: str


class AssignOwner(BaseModel):
    lead_id: str
    owner_id: str


@actions.action("lead.set_rating", connector="crm", object_type="Lead", fields=["Rating"])
def set_rating(p: SetRating) -> Write:
    """Rate the lead hot, warm or cold."""
    return Write.update(p.lead_id, {"Rating": p.rating})


@actions.action("lead.assign_owner", connector="crm", object_type="Lead", fields=["OwnerId"], risk="medium")
def assign_owner(p: AssignOwner) -> Write:
    """Assign the lead to a sales rep."""
    return Write.update(p.lead_id, {"OwnerId": p.owner_id})


# --8<-- [start:policy]
policy = default_policy(approvers=["role:sales-ops"])
policy.deny(
    "closed-leads",
    when=lambda request: request.object_type == "Lead" and request.record.get("Status") == "converted",
    reason="a converted lead is closed",
)
policy.require_approval(
    "take-over",
    when=lambda request: "OwnerId" in request.changed_fields() and request.record.get("OwnerId") is not None,
    reason="the lead already has an owner",
    approvers=["role:sales-ops"],
)
# --8<-- [end:policy]


def show(label: str, result: ActionResult) -> None:
    reasons = f" ({'; '.join(result.reasons)})" if result.reasons else ""
    print(f"{label}: {result.status.value}{reasons}")


async def main() -> None:
    db = connect("sqlite://")
    await db.open()
    crm = SimulatedCrm(db)
    # --8<-- [start:plane]
    plane = ActionPlane(
        db,
        registry=actions,
        connectors={"crm": crm},
        policy=policy,
        settings=PlaneSettings(blast_radius=BlastRadius(tenant_per_hour=3)),
    )
    # --8<-- [end:plane]
    await plane.migrate()
    await crm.migrate()
    await crm.seed_many(
        "acme", "User", {"u1": {"Name": "Ada", "IsActive": True}, "u2": {"Name": "Grace", "IsActive": True}}
    )
    await crm.seed_many(
        "acme",
        "Lead",
        {
            "L1": {"Company": "Initech", "Status": "new", "Rating": "cold", "OwnerId": None},
            "L2": {"Company": "Hooli", "Status": "new", "Rating": "cold", "OwnerId": "u2"},
            "L3": {"Company": "Globex", "Status": "converted", "Rating": "warm", "OwnerId": "u2"},
        },
    )

    print("== A call that is safe to repeat ==")
    # --8<-- [start:propose]
    result = await plane.propose(
        "lead.set_rating",
        {"lead_id": "L1", "rating": "hot"},
        scope=SCOPE,
        idempotency_key="rating:L1:2026-12-18",  # names the intent; the same key is the same action
        rationale="Asked for a quote twice this week.",
    )
    # --8<-- [end:propose]
    show("first call", result)
    repeat = await plane.propose(
        "lead.set_rating",
        {"lead_id": "L1", "rating": "hot"},
        scope=SCOPE,
        idempotency_key="rating:L1:2026-12-18",
    )
    show("same key again", repeat)
    print(f"same action: {repeat.action_id == result.action_id}, writes: {await crm.write_count('acme')}")

    print("\n== Policy rules ==")
    show(
        "a converted lead",
        await plane.propose(
            "lead.set_rating", {"lead_id": "L3", "rating": "hot"}, scope=SCOPE, idempotency_key="rating:L3"
        ),
    )
    waiting = await plane.propose(
        "lead.assign_owner", {"lead_id": "L2", "owner_id": "u1"}, scope=SCOPE, idempotency_key="owner:L2"
    )
    show("a lead that has an owner", waiting)
    assert waiting.approval_id is not None
    await plane.approvals.approve(waiting.approval_id, scope=DANA)
    # No run is waiting for this action, so the plane's housekeeping continues it.
    # A service calls tick() every few seconds, or runs plane.sweep_forever() as a task.
    await plane.tick()
    show("after dana approved", (await plane.get(waiting.action_id)).result())

    print("\n== Saying where the data came from ==")
    # --8<-- [start:provenance]
    from_email = await plane.propose(
        "lead.assign_owner",
        {"lead_id": "L1", "owner_id": "u1"},
        scope=SCOPE,
        idempotency_key="owner:L1",
        provenance=Provenance.single("email:inbound-4711", TrustLevel.EXTERNAL),
    )
    # --8<-- [end:provenance]
    show("influenced by an inbound email", from_email)

    print("\n== Shadow mode ==")
    shadow = await plane.propose(
        "lead.set_rating",
        {"lead_id": "L2", "rating": "warm"},
        scope=SCOPE,
        idempotency_key="rating:L2:shadow",
        mode="shadow",
    )
    show("in shadow mode", shadow)
    assert shadow.diff is not None
    print(f"it would have changed: {shadow.diff.describe()}")

    print("\n== Guards ==")
    show(
        "third write this hour",
        await plane.propose(
            "lead.set_rating", {"lead_id": "L2", "rating": "warm"}, scope=SCOPE, idempotency_key="rating:L2"
        ),
    )
    show(
        "fourth write this hour",
        await plane.propose(
            "lead.set_rating", {"lead_id": "L1", "rating": "warm"}, scope=SCOPE, idempotency_key="rating:L1:b"
        ),
    )
    # --8<-- [start:kill-switch]
    await plane.controls.engage("connector:crm", reason="CRM maintenance window", by="user:oncall")
    # --8<-- [end:kill-switch]
    show(
        "with the kill switch engaged",
        await plane.propose(
            "lead.set_rating", {"lead_id": "L1", "rating": "cold"}, scope=SCOPE, idempotency_key="rating:L1:c"
        ),
    )
    print(f"\nwrites the CRM received: {await crm.write_count('acme')}")
    await db.close()


if __name__ == "__main__":
    asyncio.run(main())
