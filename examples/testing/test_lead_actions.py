"""How to test governed actions.

This file is the example for the "Testing governed writes" section of the testing guide.
It declares two actions and tests what the action plane allows, what it refuses, what
needs a person, and what happens when the system of record fails or the worker dies.

The ``crm``, ``db`` and ``fake_clock`` fixtures come from Honeyguide's pytest plugins,
which the repository's ``conftest.py`` enables::

    pytest_plugins = ["honeyguide.core.testing", "honeyguide.runtime.testing", "honeyguide.actions.testing"]

Run the tests from the repository root::

    uv run pytest examples/testing
"""

from __future__ import annotations

import pytest
from pydantic import BaseModel

from honeyguide.actions import ActionPlane, ActionRegistry, ActionState, Check, SimulatedCrm, Write
from honeyguide.actions.testing import approver
from honeyguide.core import ActionResult, ActionStatus, Scope
from honeyguide.core.clock import FakeClock
from honeyguide.core.db import Database
from honeyguide.core.testing import SimulatedCrash, crash_at

SCOPE = Scope.system("acme")

actions = ActionRegistry()


class AssignOwner(BaseModel):
    lead_id: str
    owner_id: str


class MoveRegion(BaseModel):
    lead_id: str
    region: str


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


@actions.action("lead.move_region", connector="crm", object_type="Lead", fields=["Region"], risk="high")
def move_region(p: MoveRegion) -> Write:
    """Move the lead to another sales region."""
    return Write.update(p.lead_id, {"Region": p.region})


# --8<-- [start:fixtures]
@pytest.fixture
async def plane(db: Database, crm: SimulatedCrm, fake_clock: FakeClock) -> ActionPlane:
    """An action plane on the test database, writing to the simulated CRM."""
    plane = ActionPlane(db, registry=actions, connectors={"crm": crm}, clock=fake_clock)
    await plane.migrate()
    await crm.seed_many(
        "acme",
        "User",
        {"u1": {"Name": "Ada", "IsActive": True}, "u2": {"Name": "Linus", "IsActive": False}},
    )
    await crm.seed("acme", "Lead", "L1", {"Company": "Initech", "OwnerId": None, "Region": "emea"})
    return plane


async def assign(plane: ActionPlane, owner_id: str = "u1") -> ActionResult:
    return await plane.propose(
        "lead.assign_owner",
        {"lead_id": "L1", "owner_id": owner_id},
        scope=SCOPE,
        idempotency_key=f"assign-L1-{owner_id}",
    )


# --8<-- [end:fixtures]


# --8<-- [start:outcomes]
async def test_the_owner_is_written_once(plane: ActionPlane, crm: SimulatedCrm) -> None:
    result = await assign(plane)
    again = await assign(plane)  # the same idempotency key: the same action

    assert result.status is ActionStatus.SUCCEEDED
    assert again.action_id == result.action_id
    lead = await crm.get("acme", "Lead", "L1")
    assert lead is not None
    assert lead.get("OwnerId") == "u1"
    assert await crm.write_count("acme", "Lead", "L1") == 1


async def test_an_owner_who_left_is_refused(plane: ActionPlane, crm: SimulatedCrm) -> None:
    result = await assign(plane, owner_id="u2")

    assert result.status is ActionStatus.INVALID
    assert result.reasons == ["the new owner must be an active user"]
    assert await crm.write_count("acme") == 0


# --8<-- [end:outcomes]


# --8<-- [start:approval]
async def test_a_region_move_waits_for_a_person(plane: ActionPlane, crm: SimulatedCrm) -> None:
    waiting = await plane.propose(
        "lead.move_region", {"lead_id": "L1", "region": "apac"}, scope=SCOPE, idempotency_key="move-L1"
    )
    assert waiting.status is ActionStatus.AWAITING_APPROVAL
    assert waiting.approval_id is not None
    assert await crm.write_count("acme") == 0

    await plane.approvals.approve(waiting.approval_id, scope=approver("acme", "dana"))
    await plane.tick()  # housekeeping continues an action that no run is driving

    assert (await plane.get(waiting.action_id)).state is ActionState.SUCCEEDED
    assert await crm.write_count("acme") == 1


# --8<-- [end:approval]


# --8<-- [start:faults]
async def test_a_lost_response_does_not_write_twice(plane: ActionPlane, crm: SimulatedCrm) -> None:
    await crm.inject("lost_response", operation="update")  # applied, then the answer is lost

    result = await assign(plane)

    assert result.status is ActionStatus.SUCCEEDED
    assert len(await crm.writes("acme", "Lead", "L1", include_replays=True)) == 1


async def test_a_rate_limit_is_waited_out(
    plane: ActionPlane, crm: SimulatedCrm, fake_clock: FakeClock
) -> None:
    await crm.inject("rate_limit", operation="update", retry_after=90)

    result = await assign(plane)
    assert result.status is ActionStatus.PENDING_RETRY
    assert result.retry_after == fake_clock.now() + 90

    fake_clock.advance(91)
    await plane.tick()

    assert (await plane.get(result.action_id)).state is ActionState.SUCCEEDED


# --8<-- [end:faults]


# --8<-- [start:crash]
async def test_a_worker_that_dies_after_the_write_does_not_repeat_it(
    plane: ActionPlane, crm: SimulatedCrm, fake_clock: FakeClock
) -> None:
    crash_at("actions.after_write")  # the CRM has the change; the ledger does not know yet
    with pytest.raises(SimulatedCrash):
        await assign(plane)

    fake_clock.advance(31)  # the dead worker's claim on the write expires after 30 seconds
    result = await assign(plane)

    assert result.status is ActionStatus.SUCCEEDED
    assert await crm.write_count("acme", "Lead", "L1") == 1


# --8<-- [end:crash]
