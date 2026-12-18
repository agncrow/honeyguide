"""What the action plane does when the system of record misbehaves.

The simulated CRM can be told to fail the way real systems do. The script injects one
fault at a time and shows what happens to the action:

* a response that is lost after the write was applied;
* a rate limit;
* an outage that outlasts the retries;
* an outcome nobody can find out, on a target that offers no idempotency keys;

and then undoes a write that turned out to be wrong.

The clock is a fake one, so waiting two minutes for a rate limit takes no time.

Run it from the repository root::

    uv run python examples/write-back/when_the_target_misbehaves.py
"""

from __future__ import annotations

import asyncio

from pydantic import BaseModel

from honeyguide.actions import ActionPlane, ActionRegistry, SimulatedCrm, Write
from honeyguide.core import ActionResult, ConnectorCapabilities, Principal, Scope
from honeyguide.core.clock import FakeClock
from honeyguide.core.db import Database, connect
from honeyguide.core.testing import SimulatedCrash, crash_at

SCOPE = Scope(tenant_id="acme", principal=Principal(id="routing-service", kind="service"))
OPERATOR = Scope(tenant_id="acme", principal=Principal(id="sam", roles=("operator",)))

actions = ActionRegistry()


class SetRating(BaseModel):
    lead_id: str
    rating: str


@actions.action("lead.set_rating", connector="crm", object_type="Lead", fields=["Rating"])
def set_rating(p: SetRating) -> Write:
    """Rate the lead hot, warm or cold."""
    return Write.update(p.lead_id, {"Rating": p.rating})


def show(label: str, result: ActionResult) -> None:
    reasons = f" ({'; '.join(result.reasons)})" if result.reasons else ""
    print(f"{label}: {result.status.value}{reasons}")


async def rate(plane: ActionPlane, lead: str, rating: str = "hot") -> ActionResult:
    return await plane.propose(
        "lead.set_rating", {"lead_id": lead, "rating": rating}, scope=SCOPE, idempotency_key=f"rate:{lead}"
    )


async def stages(plane: ActionPlane, action_id: str) -> str:
    return " > ".join(event.stage for event in await plane.history(action_id))


async def build(
    db: Database, clock: FakeClock, name: str, capabilities: ConnectorCapabilities | None = None
) -> tuple[ActionPlane, SimulatedCrm]:
    crm = SimulatedCrm(db, name=name, clock=clock, capabilities=capabilities)
    plane = ActionPlane(db, registry=actions, connectors={"crm": crm}, clock=clock)
    await plane.migrate()
    await crm.migrate()
    for lead in ("L1", "L2", "L3", "L4"):
        await crm.seed("acme", "Lead", lead, {"Company": f"Company {lead}", "Rating": "cold"})
    return plane, crm


async def main() -> None:
    db = connect("sqlite://")
    await db.open()
    clock = FakeClock()
    plane, crm = await build(db, clock, "crm")

    print("== The response is lost after the CRM applied the write ==")
    # --8<-- [start:inject]
    await crm.inject("lost_response", operation="update")
    result = await rate(plane, "L1")
    # --8<-- [end:inject]
    show("result", result)
    print(f"stages: {await stages(plane, result.action_id)}")
    print(f"writes to L1: {await crm.write_count('acme', 'Lead', 'L1')}")

    print("\n== The CRM says: slow down for two minutes ==")
    await crm.inject("rate_limit", operation="update", retry_after=120)
    result = await rate(plane, "L2")
    show("result", result)
    assert result.retry_after is not None
    print(f"retry in {result.retry_after - clock.now():.0f} seconds")
    clock.advance(121)
    await plane.tick()  # housekeeping retries actions that no run is driving
    show("after the wait", (await plane.get(result.action_id)).result())

    print("\n== The CRM stays down ==")
    await crm.inject("transient_error", operation="update", times=10)
    result = await rate(plane, "L3")
    while not result.terminal:
        show(f"attempt {result.attempts}", result)
        clock.advance(120)
        await plane.tick()
        result = (await plane.get(result.action_id)).result()
    show("in the end", result)
    await crm.clear_faults()

    print("\n== Nobody can know whether the write happened ==")
    # This CRM has versions but no idempotency keys, so a write cannot be looked up later.
    weak = ConnectorCapabilities(conditional_writes=True, version_kind="counter")
    weak_plane, weak_crm = await build(db, clock, "old-crm", weak)
    crash_at("actions.after_write")  # the worker dies right after the CRM applied the write
    try:
        await rate(weak_plane, "L4")
    except SimulatedCrash:
        print("the worker died in the middle of the write")
    await weak_crm.human_edit("acme", "Lead", "L4", {"Rating": "warm"})
    print("a colleague sets the same field to warm")
    clock.advance(60)
    await weak_plane.tick()
    (stuck,) = await weak_plane.list_actions(scope=SCOPE, state="needs_human")
    show("result", stuck.result())
    # --8<-- [start:resolve]
    await weak_plane.resolve(
        stuck.action_id, scope=OPERATOR, applied=True, note="The CRM's history shows our write at 10:02."
    )
    # --8<-- [end:resolve]
    resolved = await weak_plane.get(stuck.action_id)
    assert resolved.resolution is not None
    print(f"resolved by {resolved.resolution['by']}: {resolved.resolution['note']}")
    print(f"writes to L4 through the API: {await weak_crm.write_count('acme', 'Lead', 'L4')}")

    print("\n== Undoing a write ==")
    (first,) = await plane.list_actions(scope=SCOPE, state="succeeded", limit=1)
    assert first.diff is not None
    print(f"the action to undo: {first.diff.describe()}")
    # --8<-- [start:compensate]
    undo = await plane.compensate(first.action_id, scope=OPERATOR, reason="Rated by mistake.")
    # --8<-- [end:compensate]
    show("compensation", undo)
    assert undo.diff is not None
    print(f"it wrote: {undo.diff.describe()}")
    await db.close()


if __name__ == "__main__":
    asyncio.run(main())
