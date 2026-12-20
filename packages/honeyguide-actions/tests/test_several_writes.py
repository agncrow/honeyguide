"""Deletes, and actions that write several records: one approval, writes in order, recovery."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from typing import Any

import pytest
from pydantic import BaseModel

from honeyguide.actions import (
    ActionPlane,
    ActionRegistry,
    ActionState,
    Check,
    PlaneSettings,
    RulePolicy,
    SimulatedCrm,
    Write,
)
from honeyguide.actions.policy import PolicyInput, default_policy
from honeyguide.actions.testing import approver
from honeyguide.core import ActionStatus, ConnectorCapabilities, Scope
from honeyguide.core.clock import FakeClock
from honeyguide.core.connectors import DeleteConnector
from honeyguide.core.db import Database
from honeyguide.core.errors import ValidationFailedError
from honeyguide.core.testing import SimulatedCrash, crash_at

PlaneFactory = Callable[..., Awaitable[ActionPlane]]
CLAIM = 30.0
MERGE = {"keep": "L1", "drop": "L2", "task_id": "T1"}


class Drop(BaseModel):
    lead_id: str


class Merge(BaseModel):
    keep: str
    drop: str
    task_id: str


class Many(BaseModel):
    count: int


def build_registry() -> ActionRegistry:
    registry = ActionRegistry()

    @registry.action("lead.delete", connector="crm", object_type="Lead", risk="medium")
    def delete_lead(p: Drop) -> Write:
        """Delete a lead."""
        return Write.delete(p.lead_id)

    @registry.action("lead.merge", connector="crm", object_type="Lead", fields=["Rating", "Task.WhoId"])
    def merge(p: Merge) -> Write:
        """Keep one lead, move the other's task to it, and delete the other."""
        return Write.several(
            Write.update(p.keep, {"Rating": "hot"}),
            Write.update(p.task_id, {"WhoId": p.keep}, object_type="Task"),
            Write.delete(p.drop),
        )

    @merge.invariant
    def two_leads(check: Check[Merge]) -> str | None:
        if check.params.keep == check.params.drop:
            return "a lead cannot be merged into itself"
        assert len(check.records) == 3 and check.record is None
        return None

    @registry.action(
        "lead.rate_and_task",
        connector="crm",
        object_type="Lead",
        fields=["Rating", "Task.Subject", "Task.OwnerId", "Task.WhoId", "Task.Status"],
    )
    def rate_and_task(p: Merge) -> Write:
        """Rate a lead hot and create a task for it."""
        return Write.several(
            Write.update(p.keep, {"Rating": "hot"}),
            Write.create(
                {"Subject": "Call back", "OwnerId": "u1", "WhoId": p.keep, "Status": "open"},
                record_id=p.task_id,
                object_type="Task",
            ),
        )

    @registry.action("lead.too_many", connector="crm", object_type="Lead", fields=["Rating"])
    def too_many(p: Many) -> Write:
        """Rate many leads."""
        return Write.several(*(Write.update(f"L{n}", {"Rating": "hot"}) for n in range(p.count)))

    @registry.action("lead.untidy", connector="crm", object_type="Lead", fields=["Rating"])
    def untidy(p: Merge) -> Write:
        """Writes that the plane refuses to make."""
        return Write.several(
            Write.update(p.keep, {"Rating": "hot"}),
            Write.update(p.task_id, {"Subject": "not allowed"}, object_type="Task"),
            Write.several(Write.delete(p.drop)),
        )

    return registry


def allow_all() -> RulePolicy:
    return RulePolicy(default="allow")


@pytest.fixture
async def crm_world(world: SimulatedCrm) -> SimulatedCrm:
    await world.seed("tenant-a", "Task", "T1", {"Subject": "Call Globex", "Status": "open", "WhoId": "L2"})
    return world


@pytest.fixture
def make(db: Database, fake_clock: FakeClock, crm_world: SimulatedCrm) -> PlaneFactory:
    async def build(**options: Any) -> ActionPlane:
        options.setdefault("registry", build_registry())
        options.setdefault("connectors", {"crm": crm_world})
        options.setdefault("clock", fake_clock)
        options.setdefault("policy", allow_all())
        plane = ActionPlane(db, **options)
        await plane.migrate()
        return plane

    return build


async def stages(plane: ActionPlane, action_id: str) -> list[str]:
    return [event.stage for event in await plane.history(action_id)]


async def fields(world: SimulatedCrm, object_type: str, record_id: str) -> Mapping[str, Any] | None:
    record = await world.get("tenant-a", object_type, record_id)
    return None if record is None else record.fields


# -- deletes ---------------------------------------------------------------------------------------


async def test_a_delete_needs_approval_by_default_and_shows_what_will_be_gone(
    make: PlaneFactory, crm_world: SimulatedCrm, scope: Scope
) -> None:
    plane = await make(policy=default_policy())
    waiting = await plane.propose("lead.delete", {"lead_id": "L2"}, scope=scope, idempotency_key="d")

    assert waiting.status is ActionStatus.AWAITING_APPROVAL
    assert waiting.decision is not None and waiting.decision.rule_ids == ["delete"]
    diff = waiting.diff
    assert diff is not None and diff.operation == "delete" and diff.record_version == "1"
    assert diff.describe() == "delete Lead/L2"
    assert {change.field: (change.before, change.after) for change in diff.changes} == {
        "Company": ("Globex", None),
        "OwnerId": ("u2", None),
        "Rating": ("warm", None),
        "Region": ("amer", None),
        "Status": ("new", None),
    }
    request = await plane.approvals.get(waiting.approval_id or "")
    assert request.diff == diff and request.summary == "delete Lead/L2"

    await plane.approvals.approve(waiting.approval_id or "", scope=approver())
    done = await plane.resume(waiting.action_id)

    assert done.status is ActionStatus.SUCCEEDED
    assert await fields(crm_world, "Lead", "L2") is None
    (write,) = await crm_world.writes("tenant-a", "Lead", "L2")
    assert write.operation == "delete" and write.changes["Company"] == "Globex"
    assert write.idempotency_key == done.action_id
    assert (await stages(plane, done.action_id))[-4:] == ["reserved", "executing", "written", "verified"]
    record = await plane.get(done.action_id)
    assert record.operation == "delete" and record.writes == 1


async def test_a_delete_of_a_record_that_is_gone_is_a_noop(make: PlaneFactory, scope: Scope) -> None:
    plane = await make()
    result = await plane.propose("lead.delete", {"lead_id": "L9"}, scope=scope, idempotency_key="d")

    assert result.status is ActionStatus.NOOP and result.ok
    assert result.reasons == ["the record does not exist"]
    assert result.diff is not None and result.diff.describe() == "delete Lead/L9 (already gone)"


async def test_an_approved_delete_is_asked_again_when_the_record_changed(
    make: PlaneFactory, crm_world: SimulatedCrm, scope: Scope
) -> None:
    plane = await make(policy=default_policy())
    waiting = await plane.propose("lead.delete", {"lead_id": "L2"}, scope=scope, idempotency_key="d")
    await plane.approvals.approve(waiting.approval_id or "", scope=approver())
    await crm_world.human_edit("tenant-a", "Lead", "L2", {"Rating": "hot"})

    again = await plane.resume(waiting.action_id)

    assert again.status is ActionStatus.AWAITING_APPROVAL
    assert again.approval_id != waiting.approval_id
    assert again.diff is not None and ("Rating", "hot") in [(c.field, c.before) for c in again.diff.changes]
    assert await fields(crm_world, "Lead", "L2") is not None


async def test_someone_else_deleting_first_is_a_noop(
    make: PlaneFactory, crm_world: SimulatedCrm, scope: Scope
) -> None:
    plane = await make(policy=default_policy())
    waiting = await plane.propose("lead.delete", {"lead_id": "L2"}, scope=scope, idempotency_key="d")
    await plane.approvals.approve(waiting.approval_id or "", scope=approver())
    await crm_world.delete(scope, "Lead", "L2")

    done = await plane.resume(waiting.action_id)

    assert done.status is ActionStatus.NOOP and done.reasons == ["the record does not exist"]


@pytest.mark.parametrize(
    "capabilities",
    [
        ConnectorCapabilities(
            conditional_writes=True, idempotency_keys=True, idempotency_lookup=True, version_kind="counter"
        ),
        ConnectorCapabilities(conditional_writes=True, version_kind="counter"),
    ],
    ids=["keys", "conditional"],
)
async def test_a_delete_whose_answer_was_lost_is_found_out_from_the_record(
    db: Database,
    make: PlaneFactory,
    fake_clock: FakeClock,
    scope: Scope,
    capabilities: ConnectorCapabilities,
) -> None:
    world = SimulatedCrm(db, clock=fake_clock, capabilities=capabilities)
    await world.seed("tenant-a", "Lead", "L2", {"Company": "Globex", "Status": "new"})
    plane = await make(connectors={"crm": world})
    await world.inject("lost_response", operation="delete")

    result = await plane.propose("lead.delete", {"lead_id": "L2"}, scope=scope, idempotency_key="d")

    assert result.status is ActionStatus.SUCCEEDED
    assert await world.get("tenant-a", "Lead", "L2") is None
    assert [w.operation for w in await world.writes("tenant-a", "Lead", "L2", include_replays=True)] == [
        "delete"
    ]
    reconciled = [e for e in await plane.history(result.action_id) if e.stage == "reconciled"]
    assert [e.data["outcome"] for e in reconciled] == ["applied"]


async def test_a_delete_cannot_be_compensated(make: PlaneFactory, scope: Scope) -> None:
    plane = await make()
    done = await plane.propose("lead.delete", {"lead_id": "L2"}, scope=scope, idempotency_key="d")
    assert done.status is ActionStatus.SUCCEEDED

    with pytest.raises(ValidationFailedError, match="a delete cannot be compensated"):
        await plane.compensate(done.action_id, scope=scope)


async def test_a_connector_that_does_not_delete_is_refused(
    make: PlaneFactory, crm_world: SimulatedCrm, scope: Scope
) -> None:
    class NoDeletes:
        """Everything of the simulated CRM except its delete."""

        def __init__(self, inner: SimulatedCrm) -> None:
            self.name = inner.name
            self.capabilities = inner.capabilities
            self.object_spec = inner.object_spec
            self.read = inner.read
            self.query = inner.query
            self.update = inner.update
            self.create = inner.create
            self.find_by_idempotency_key = inner.find_by_idempotency_key

    connector = NoDeletes(crm_world)
    assert not isinstance(connector, DeleteConnector)
    plane = await make(connectors={"crm": connector})

    single = await plane.propose("lead.delete", {"lead_id": "L2"}, scope=scope, idempotency_key="d")
    several = await plane.propose("lead.merge", MERGE, scope=scope, idempotency_key="m")

    assert single.status is ActionStatus.INVALID
    assert single.reasons == ["connector 'crm' does not delete records"]
    assert several.reasons == ["write 3: connector 'crm' does not delete records"]


# -- several writes ----------------------------------------------------------------------------------


async def test_several_writes_are_made_in_order_each_once_and_verified(
    make: PlaneFactory, crm_world: SimulatedCrm, scope: Scope
) -> None:
    plane = await make()
    result = await plane.propose("lead.merge", MERGE, scope=scope, idempotency_key="m")

    assert result.status is ActionStatus.SUCCEEDED, result.reasons
    diff = result.diff
    assert diff is not None and diff.operation == "several" and diff.writes == 3
    assert diff.describe() == (
        "3 writes: update Lead/L1 (Rating: 'cold' -> 'hot'); "
        "update Task/T1 (WhoId: 'L2' -> 'L1'); delete Lead/L2"
    )
    assert result.receipt is not None and [r.id for r in result.receipt.parts] == ["L1", "T1", "L2"]
    assert (await fields(crm_world, "Lead", "L1") or {})["Rating"] == "hot"
    assert (await fields(crm_world, "Task", "T1") or {})["WhoId"] == "L1"
    assert await fields(crm_world, "Lead", "L2") is None

    writes = sorted(await crm_world.writes("tenant-a"), key=lambda w: w.id)
    assert [(w.object_type, w.record_id, w.operation, w.idempotency_key) for w in writes] == [
        ("Lead", "L1", "update", f"{result.action_id}:1"),
        ("Task", "T1", "update", f"{result.action_id}:2"),
        ("Lead", "L2", "delete", f"{result.action_id}:3"),
    ]
    assert await stages(plane, result.action_id) == [
        "proposed",
        "validated",
        "previewed",
        "decided",
        "ready",
        "reserved",
        "executing",
        "part_written",
        "part_written",
        "written",
        "verified",
    ]
    record = await plane.get(result.action_id)
    assert record.operation == "several" and record.writes == 3 and record.record_id is None


async def test_one_approval_covers_all_the_writes(
    make: PlaneFactory, crm_world: SimulatedCrm, scope: Scope
) -> None:
    plane = await make(policy=default_policy())
    waiting = await plane.propose("lead.merge", MERGE, scope=scope, idempotency_key="m")

    assert waiting.status is ActionStatus.AWAITING_APPROVAL
    assert waiting.decision is not None and waiting.decision.rule_ids == ["delete"]
    assert await crm_world.write_count() == 0
    request = await plane.approvals.get(waiting.approval_id or "")
    assert [part.operation for part in request.diff.parts] == ["update", "update", "delete"]

    await plane.approvals.approve(waiting.approval_id or "", scope=approver())
    done = await plane.resume(waiting.action_id)

    assert done.status is ActionStatus.SUCCEEDED
    assert await crm_world.write_count() == 3
    assert len(await plane.approvals.for_action(waiting.action_id)) == 1


async def test_policy_sees_every_write(make: PlaneFactory, scope: Scope) -> None:
    seen: list[PolicyInput] = []
    policy = RulePolicy(default="allow")
    policy.deny("look", when=lambda r: seen.append(r) or False, reason="never")
    plane = await make(policy=policy)
    await plane.propose("lead.merge", MERGE, scope=scope, idempotency_key="m")

    request = seen[0]
    assert request.operation == "several" and request.operations() == {"update", "delete"}
    assert request.changed_fields() == {"Rating", "WhoId"} and request.writes() == 3
    document = request.document()
    assert document["operations"] == ["delete", "update"]
    assert [(w["operation"], w["object_type"], w["record_id"]) for w in document["writes"]] == [
        ("update", "Lead", "L1"),
        ("update", "Task", "T1"),
        ("delete", "Lead", "L2"),
    ]


async def test_writes_already_in_place_are_skipped_and_all_in_place_is_a_noop(
    make: PlaneFactory, crm_world: SimulatedCrm, scope: Scope
) -> None:
    await crm_world.human_edit("tenant-a", "Lead", "L1", {"Rating": "hot"})
    plane = await make()
    result = await plane.propose("lead.merge", MERGE, scope=scope, idempotency_key="m")

    assert result.status is ActionStatus.SUCCEEDED
    assert result.diff is not None and result.diff.writes == 2
    assert result.diff.parts[0].describe() == "update Lead/L1 (no change)"
    assert [w.record_id for w in await crm_world.writes("tenant-a") if w.actor.startswith("api:")] == [
        "T1",
        "L2",
    ]

    again = await plane.propose("lead.merge", MERGE, scope=scope, idempotency_key="m2")
    assert again.status is ActionStatus.NOOP
    assert again.reasons == ["nothing to write: every record is already as this action would leave it"]


async def test_a_refused_write_leaves_the_earlier_ones_in_place_and_says_which(
    make: PlaneFactory, crm_world: SimulatedCrm, scope: Scope
) -> None:
    plane = await make()
    await crm_world.inject("permanent_error", operation="delete")

    result = await plane.propose("lead.merge", MERGE, scope=scope, idempotency_key="m")

    assert result.status is ActionStatus.FAILED
    assert result.reasons == [
        "the target rejected write 3 of 3 (delete Lead/L2): crm: simulated 400, the request was rejected",
        "2 of 3 writes were made before the action stopped, and stay in place: "
        "1. update Lead/L1 (Rating: 'cold' -> 'hot'); 2. update Task/T1 (WhoId: 'L2' -> 'L1')",
    ]
    assert result.receipt is not None and len(result.receipt.parts) == 2
    assert (await fields(crm_world, "Lead", "L1") or {})["Rating"] == "hot"
    assert await fields(crm_world, "Lead", "L2") is not None


async def test_the_updates_of_a_half_done_action_can_be_compensated(
    make: PlaneFactory, crm_world: SimulatedCrm, scope: Scope
) -> None:
    plane = await make()
    await crm_world.inject("permanent_error", operation="delete")
    failed = await plane.propose("lead.merge", MERGE, scope=scope, idempotency_key="m")
    assert failed.status is ActionStatus.FAILED

    undone = await plane.compensate(failed.action_id, scope=scope, reason="the merge failed")

    assert undone.status is ActionStatus.SUCCEEDED, undone.reasons
    assert undone.diff is not None
    assert [part.describe() for part in undone.diff.parts] == [
        "update Task/T1 (WhoId: 'L1' -> 'L2')",
        "update Lead/L1 (Rating: 'hot' -> 'cold')",
    ]
    assert (await fields(crm_world, "Lead", "L1") or {})["Rating"] == "cold"
    assert (await fields(crm_world, "Task", "T1") or {})["WhoId"] == "L2"
    assert (await plane.get(failed.action_id)).compensated_by == undone.action_id


async def test_an_action_that_deleted_a_record_cannot_be_compensated(
    make: PlaneFactory, scope: Scope
) -> None:
    plane = await make()
    done = await plane.propose("lead.merge", MERGE, scope=scope, idempotency_key="m")

    with pytest.raises(ValidationFailedError, match=r"cannot be undone: 3\. delete Lead/L2"):
        await plane.compensate(done.action_id, scope=scope)


async def test_a_record_that_changed_between_writes_is_decided_again(
    make: PlaneFactory, crm_world: SimulatedCrm, scope: Scope
) -> None:
    plane = await make(settings=PlaneSettings(max_conflicts=3))
    # The third write's record changes after the first two writes were made.
    await crm_world.inject("version_conflict", operation="delete")

    result = await plane.propose("lead.merge", MERGE, scope=scope, idempotency_key="m")

    assert result.status is ActionStatus.SUCCEEDED, result.reasons
    history = await stages(plane, result.action_id)
    assert history.count("version_conflict") == 1 and history.count("part_written") == 2
    writes = sorted(await crm_world.writes("tenant-a"), key=lambda w: w.id)
    assert [w.record_id for w in writes] == ["L1", "T1", "L2"]


@pytest.mark.parametrize(
    ("point", "hit"),
    [
        ("actions.before_write", 2),  # the first write is made and recorded; the second is not sent
        ("actions.after_write", 2),  # the second write is made; the ledger does not know yet
        ("actions.after_write", 3),  # the last write is made; the ledger does not know yet
    ],
)
@pytest.mark.parametrize("keys", [True, False], ids=["keys", "conditional"])
async def test_a_crash_between_writes_goes_on_from_the_first_write_not_made(
    db: Database,
    make: PlaneFactory,
    fake_clock: FakeClock,
    scope: Scope,
    point: str,
    hit: int,
    keys: bool,
) -> None:
    capabilities = ConnectorCapabilities(
        conditional_writes=True, idempotency_keys=keys, idempotency_lookup=keys, version_kind="counter"
    )
    world = SimulatedCrm(db, clock=fake_clock, capabilities=capabilities)
    await world.seed("tenant-a", "User", "u1", {"Name": "Ada", "IsActive": True})
    await world.seed("tenant-a", "Lead", "L1", {"Company": "Acme", "Rating": "cold"})
    await world.seed("tenant-a", "Lead", "L2", {"Company": "Globex", "Rating": "warm"})
    await world.seed("tenant-a", "Task", "T1", {"Subject": "Call Globex", "WhoId": "L2"})
    plane = await make(connectors={"crm": world})

    crash_at(point, on_hit=hit)
    with pytest.raises(SimulatedCrash):
        await plane.propose("lead.merge", MERGE, scope=scope, idempotency_key="m")
    (record,) = await plane.list_actions(scope=scope)
    assert record.state is ActionState.EXECUTING

    fake_clock.advance(CLAIM + 1)
    result = await plane.propose("lead.merge", MERGE, scope=scope, idempotency_key="m")

    assert result.status is ActionStatus.SUCCEEDED, result.reasons
    writes = sorted(await world.writes("tenant-a", include_replays=True), key=lambda w: w.id)
    assert [(w.record_id, w.operation) for w in writes] == [
        ("L1", "update"),
        ("T1", "update"),
        ("L2", "delete"),
    ]
    assert result.receipt is not None and [r.id for r in result.receipt.parts] == ["L1", "T1", "L2"]
    assert "reconciled" in await stages(plane, result.action_id)


async def test_a_create_among_several_writes(
    make: PlaneFactory, crm_world: SimulatedCrm, scope: Scope
) -> None:
    plane = await make()
    result = await plane.propose(
        "lead.rate_and_task", {"keep": "L1", "drop": "-", "task_id": "T9"}, scope=scope, idempotency_key="r"
    )

    assert result.status is ActionStatus.SUCCEEDED, result.reasons
    assert result.receipt is not None and result.receipt.parts[1].created
    assert (await fields(crm_world, "Task", "T9") or {})["WhoId"] == "L1"
    with pytest.raises(ValidationFailedError, match=r"cannot be undone: 2\. create Task"):
        await plane.compensate(result.action_id, scope=scope)


async def test_what_the_plane_refuses_to_plan(make: PlaneFactory, scope: Scope) -> None:
    plane = await make()
    untidy = await plane.propose("lead.untidy", MERGE, scope=scope, idempotency_key="u")
    too_many = await plane.propose("lead.too_many", {"count": 51}, scope=scope, idempotency_key="t")
    none = await plane.propose("lead.too_many", {"count": 0}, scope=scope, idempotency_key="n")

    assert untidy.status is ActionStatus.INVALID
    assert untidy.reasons == [
        "write 2: field 'Task.Subject' is not on this action's allowlist",
        "write 3 is several writes itself: list them all in one Write.several(...)",
    ]
    assert too_many.reasons == ["the action asks for 51 writes; one action makes at most 50"]
    assert none.reasons == ["the action asks for several writes and gives none"]


async def test_the_blast_radius_counts_each_record(make: PlaneFactory, scope: Scope) -> None:
    from honeyguide.actions import BlastRadius

    plane = await make(settings=PlaneSettings(blast_radius=BlastRadius(tenant_per_hour=2)))
    result = await plane.propose("lead.merge", MERGE, scope=scope, idempotency_key="m")

    assert result.status is ActionStatus.BLOCKED
    assert result.reasons == [
        "blast-radius cap: the tenant made 0 writes in the last hour, and this action writes 3 records (limit 2)"
    ]
