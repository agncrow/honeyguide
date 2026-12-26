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
    BlastRadius,
    Check,
    PlaneSettings,
    RulePolicy,
    SimulatedCrm,
    Write,
)
from honeyguide.actions.policy import PolicyInput, default_policy
from honeyguide.actions.testing import approver
from honeyguide.core import (
    ActionOrigin,
    ActionProposal,
    ActionResult,
    ActionStatus,
    ConnectorCapabilities,
    RunStatus,
    Scope,
)
from honeyguide.core.clock import FakeClock
from honeyguide.core.connectors import DeleteConnector
from honeyguide.core.db import Database
from honeyguide.core.errors import ValidationFailedError
from honeyguide.core.testing import SimulatedCrash, crash_at

PlaneFactory = Callable[..., Awaitable[ActionPlane]]
CLAIM = 30.0
MERGE = {"keep": "L1", "drop": "L2", "task_id": "T1"}
FIRST_TWO = "1. update Lead/L1 (Rating: 'cold' -> 'hot'); 2. update Task/T1 (WhoId: 'L2' -> 'L1')"
STAY_IN_PLACE = f"2 of 3 writes were made before the action stopped, and stay in place: {FIRST_TWO}"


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


async def test_a_record_is_written_once_by_one_action(
    make: PlaneFactory, crm_world: SimulatedCrm, scope: Scope
) -> None:
    registry = ActionRegistry()

    @registry.action("lead.untidy", connector="crm", object_type="Lead", fields=["Rating", "Task.Subject"])
    def untidy(p: Merge) -> Write:
        """Rate a lead and delete it."""
        return Write.several(
            Write.update(p.keep, {"Rating": "hot"}),
            Write.update(p.keep, {"Subject": "a task with the id of a lead"}, object_type="Task"),
            Write.create({"Subject": "one"}, object_type="Task"),
            Write.create({"Subject": "two"}, object_type="Task"),
            Write.delete(p.keep, object_type="Lead"),
        )

    plane = await make(registry=registry)
    result = await plane.propose("lead.untidy", MERGE, scope=scope, idempotency_key="u")

    assert result.status is ActionStatus.INVALID
    assert result.reasons == [
        "write 5 is for Lead/L1, as write 1 is: an action writes a record once, so put its changes into one write"
    ]
    assert await crm_world.write_count() == 0


async def test_the_blast_radius_counts_each_record(make: PlaneFactory, scope: Scope) -> None:
    plane = await make(settings=PlaneSettings(blast_radius=BlastRadius(tenant_per_hour=2)))
    result = await plane.propose("lead.merge", MERGE, scope=scope, idempotency_key="m")

    assert result.status is ActionStatus.BLOCKED
    assert result.reasons == [
        "blast-radius cap: the tenant made 0 writes in the last hour, and this action writes 3 records (limit 2)"
    ]


# -- a record that changes halfway -------------------------------------------------------------------------


@pytest.fixture
def edited_halfway(crm_world: SimulatedCrm, monkeypatch: pytest.MonkeyPatch) -> SimulatedCrm:
    """Someone edits the lead that is to be deleted, right after the first two writes were made."""
    update = crm_world.update

    async def update_and_edit(scope: Scope, object_type: str, *args: Any, **options: Any) -> Any:
        receipt = await update(scope, object_type, *args, **options)
        if object_type == "Task" and crm_world.update is update_and_edit:
            monkeypatch.setattr(crm_world, "update", update)
            await crm_world.human_edit("tenant-a", "Lead", "L2", {"Company": "Globex Corporation"})
        return receipt

    monkeypatch.setattr(crm_world, "update", update_and_edit)
    return crm_world


async def merge_halfway(plane: ActionPlane, scope: Scope) -> ActionResult:
    """A merge that waits for a second approval, after two of its three writes."""
    asked = await plane.propose("lead.merge", MERGE, scope=scope, idempotency_key="m")
    await plane.approvals.approve(asked.approval_id or "", scope=approver())
    asked_again = await plane.resume(asked.action_id)
    assert asked_again.status is ActionStatus.AWAITING_APPROVAL
    assert asked_again.approval_id != asked.approval_id
    return asked_again


async def api_writes(world: SimulatedCrm) -> list[tuple[str | None, str]]:
    writes = sorted(await world.writes("tenant-a", include_replays=True), key=lambda write: write.id)
    return [(w.record_id, w.operation) for w in writes if w.actor.startswith("api:")]


async def test_the_rest_of_a_half_done_action_is_approved_again(
    make: PlaneFactory, edited_halfway: SimulatedCrm, scope: Scope
) -> None:
    plane = await make(policy=default_policy())
    waiting = await merge_halfway(plane, scope)

    request = await plane.approvals.get(waiting.approval_id or "")
    # The approver sees the whole change, and which part of it is made already.
    assert [part.describe() for part in request.diff.parts] == [
        "update Lead/L1 (Rating: 'cold' -> 'hot')",
        "update Task/T1 (WhoId: 'L2' -> 'L1')",
        "delete Lead/L2",
    ]
    assert request.reasons[-1] == f"2 of 3 writes are made already, and this is about the rest: {FIRST_TWO}"
    assert waiting.reasons == request.reasons
    gone = {change.field: change.before for change in request.diff.parts[2].changes}
    assert gone["Company"] == "Globex Corporation"

    await plane.approvals.approve(request.approval_id, scope=approver())
    done = await plane.resume(waiting.action_id)

    assert done.status is ActionStatus.SUCCEEDED, done.reasons
    assert await api_writes(edited_halfway) == [("L1", "update"), ("T1", "update"), ("L2", "delete")]


async def test_a_half_done_action_that_is_rejected_says_what_it_wrote_and_can_be_compensated(
    make: PlaneFactory, edited_halfway: SimulatedCrm, scope: Scope
) -> None:
    plane = await make(policy=default_policy())
    waiting = await merge_halfway(plane, scope)
    with pytest.raises(ValidationFailedError, match="awaiting_approval; it can be compensated once it has"):
        await plane.compensate(waiting.action_id, scope=scope)

    await plane.approvals.reject(waiting.approval_id or "", scope=approver(), comment="keep Globex")
    rejected = await plane.resume(waiting.action_id)

    assert rejected.status is ActionStatus.REJECTED
    assert rejected.reasons == ["rejected by dana: keep Globex", STAY_IN_PLACE]
    undone = await plane.compensate(waiting.action_id, scope=scope)
    assert undone.status is ActionStatus.SUCCEEDED, undone.reasons
    assert (await fields(edited_halfway, "Lead", "L1") or {})["Rating"] == "cold"
    assert (await fields(edited_halfway, "Task", "T1") or {})["WhoId"] == "L2"


async def test_business_rules_are_not_asked_about_a_half_done_action(
    make: PlaneFactory, edited_halfway: SimulatedCrm, scope: Scope
) -> None:
    registry = build_registry()

    def not_hot_yet(check: Check[Merge]) -> str | None:
        kept = check.records[0]
        assert kept is not None
        return "the lead is hot already" if kept.get("Rating") == "hot" else None

    registry.get("lead.merge").invariants.append(not_hot_yet)
    plane = await make(registry=registry)
    result = await plane.propose("lead.merge", MERGE, scope=scope, idempotency_key="m")

    assert result.status is ActionStatus.SUCCEEDED, result.reasons
    assert (await stages(plane, result.action_id)).count("diff_changed") == 1


@pytest.mark.parametrize("noticed", ["when it is sent", "after a conflict"])
async def test_what_someone_else_deleted_halfway_is_not_a_write_of_the_action(
    make: PlaneFactory,
    crm_world: SimulatedCrm,
    scope: Scope,
    monkeypatch: pytest.MonkeyPatch,
    noticed: str,
) -> None:
    update = crm_world.update

    async def update_and_delete(scope: Scope, object_type: str, *args: Any, **options: Any) -> Any:
        receipt = await update(scope, object_type, *args, **options)
        if object_type == "Task":
            monkeypatch.setattr(crm_world, "update", update)
            await crm_world.delete(Scope.system("tenant-a"), "Lead", "L2")
            if noticed == "after a conflict":
                await crm_world.inject("version_conflict", operation="delete")
        return receipt

    monkeypatch.setattr(crm_world, "update", update_and_delete)
    plane = await make()
    result = await plane.propose("lead.merge", MERGE, scope=scope, idempotency_key="m")

    assert result.status is ActionStatus.SUCCEEDED, result.reasons
    record = await plane.get(result.action_id)
    assert record.diff is not None and record.writes == 2 and record.diff_hash == record.diff.hash
    assert record.diff.parts[2].describe() == "delete Lead/L2 (already gone)"
    assert record.receipt is not None and [part.id for part in record.receipt.parts] == ["L1", "T1", "L2"]
    undone = await plane.compensate(result.action_id, scope=scope)  # both of its own writes are updates
    assert undone.status is ActionStatus.SUCCEEDED, undone.reasons


async def test_an_action_whose_code_changed_halfway_stops(
    make: PlaneFactory, edited_halfway: SimulatedCrm, scope: Scope
) -> None:
    old = await make(policy=default_policy())
    waiting = await merge_halfway(old, scope)
    await old.approvals.approve(waiting.approval_id or "", scope=approver())

    registry = ActionRegistry()

    @registry.action("lead.merge", connector="crm", object_type="Lead", fields=["Rating", "Task.WhoId"])
    def merge(p: Merge) -> Write:
        """The next release, which moves the task first."""
        return Write.several(
            Write.update(p.task_id, {"WhoId": p.keep}, object_type="Task"),
            Write.update(p.keep, {"Rating": "hot"}),
            Write.delete(p.drop),
        )

    new = await make(registry=registry, policy=default_policy())
    result = await new.resume(waiting.action_id)

    assert result.status is ActionStatus.FAILED
    assert result.reasons == [
        "the action's code changed halfway: it no longer starts with the writes it has already made",
        STAY_IN_PLACE,
    ]
    assert await fields(edited_halfway, "Lead", "L2") is not None


# -- half-done actions under the caps ----------------------------------------------------------------------


async def test_the_writes_of_an_action_that_failed_halfway_count_against_the_caps(
    make: PlaneFactory, crm_world: SimulatedCrm, scope: Scope
) -> None:
    plane = await make(settings=PlaneSettings(blast_radius=BlastRadius(tenant_per_hour=3)))
    await crm_world.inject("permanent_error", operation="delete")
    failed = await plane.propose("lead.merge", MERGE, scope=scope, idempotency_key="m")
    assert failed.status is ActionStatus.FAILED and (await plane.get(failed.action_id)).writes == 2

    two = await plane.propose(
        "lead.rate_and_task", {"keep": "L3", "drop": "-", "task_id": "T2"}, scope=scope, idempotency_key="2"
    )
    one = await plane.propose("lead.delete", {"lead_id": "L3"}, scope=scope, idempotency_key="1")

    assert two.status is ActionStatus.BLOCKED
    assert two.reasons == [
        "blast-radius cap: the tenant made 2 writes in the last hour, and this action writes 2 records (limit 3)"
    ]
    assert one.status is ActionStatus.SUCCEEDED


async def test_an_action_that_goes_on_halfway_does_not_count_its_first_writes_twice(
    make: PlaneFactory, edited_halfway: SimulatedCrm, scope: Scope
) -> None:
    plane = await make(
        policy=default_policy(), settings=PlaneSettings(blast_radius=BlastRadius(tenant_per_hour=3))
    )
    waiting = await merge_halfway(plane, scope)
    radius = await plane.ledger.blast_radius(tenant_id="tenant-a", workflow=None, run_id=None)
    assert radius["tenant_last_hour"] == 2

    await plane.approvals.approve(waiting.approval_id or "", scope=approver())
    done = await plane.resume(waiting.action_id)

    assert done.status is ActionStatus.SUCCEEDED, done.reasons
    radius = await plane.ledger.blast_radius(tenant_id="tenant-a", workflow=None, run_id=None)
    assert radius["tenant_last_hour"] == 3


async def test_a_cap_that_stops_the_rest_says_what_was_written(
    make: PlaneFactory, edited_halfway: SimulatedCrm, scope: Scope
) -> None:
    plane = await make(
        policy=default_policy(), settings=PlaneSettings(blast_radius=BlastRadius(tenant_per_hour=3))
    )
    waiting = await merge_halfway(plane, scope)
    other = ActionRegistry()

    @other.action("lead.rate", connector="crm", object_type="Lead", fields=["Rating"], risk="low")
    def rate(p: Drop) -> Write:
        """Rate a lead hot."""
        return Write.update(p.lead_id, {"Rating": "hot"})

    meanwhile = await make(registry=other)
    rated = await meanwhile.propose("lead.rate", {"lead_id": "L3"}, scope=scope, idempotency_key="r")
    assert rated.status is ActionStatus.SUCCEEDED

    await plane.approvals.approve(waiting.approval_id or "", scope=approver())
    result = await plane.resume(waiting.action_id)

    assert result.status is ActionStatus.BLOCKED
    assert result.reasons == [
        "blast-radius cap: the tenant made 3 writes in the last hour (limit 3)",
        STAY_IN_PLACE,
    ]


# -- a run that ends halfway -------------------------------------------------------------------------------


class Runs:
    """A runtime whose only run ends when a test says so."""

    def __init__(self) -> None:
        self.status = RunStatus.RUNNING

    async def signal(self, *args: Any, **options: Any) -> bool:
        return False

    async def get(self, run_id: str) -> Any:
        return type("Run", (), {"status": self.status})


async def cancelled_halfway(plane: ActionPlane, clock: FakeClock, scope: Scope) -> tuple[Any, ...]:
    """A merge whose run dies before the third write and does not come back."""
    runs = Runs()
    plane.connect(runs)
    proposal = ActionProposal(action="lead.merge", params=MERGE)
    submit = {"scope": scope, "action_id": "act_1", "origin": ActionOrigin(run_id="run-1")}
    crash_at("actions.before_write", on_hit=3)
    with pytest.raises(SimulatedCrash):
        await plane.submit(proposal, **submit)  # type: ignore[arg-type]
    runs.status = RunStatus.FAILED
    for _ in range(2):  # the first round finds out about the third write, the second cancels the action
        clock.advance(301)
        await plane.tick()
    return proposal, submit


async def test_an_action_cancelled_halfway_says_what_it_wrote_and_goes_on_with_its_run(
    make: PlaneFactory, crm_world: SimulatedCrm, fake_clock: FakeClock, scope: Scope
) -> None:
    plane = await make()
    proposal, submit = await cancelled_halfway(plane, fake_clock, scope)

    record = await plane.get("act_1")
    assert record.state is ActionState.CANCELLED
    assert record.reasons == ["the run that proposed this action ended (failed)", STAY_IN_PLACE]
    assert (await plane.history("act_1"))[-1].data["reasons"] == record.reasons
    radius = await plane.ledger.blast_radius(tenant_id="tenant-a", workflow=None, run_id="run-1")
    assert radius["run"] == 2

    done = await plane.submit(proposal, **submit)  # the run was retried
    assert done.status is ActionStatus.SUCCEEDED, done.reasons
    assert await api_writes(crm_world) == [("L1", "update"), ("T1", "update"), ("L2", "delete")]
    assert done.diff is not None and done.diff.writes == 3


async def test_an_action_that_was_compensated_is_not_reopened(
    make: PlaneFactory, crm_world: SimulatedCrm, fake_clock: FakeClock, scope: Scope
) -> None:
    plane = await make()
    proposal, submit = await cancelled_halfway(plane, fake_clock, scope)
    undone = await plane.compensate("act_1", scope=scope)
    assert undone.status is ActionStatus.SUCCEEDED, undone.reasons
    before = await crm_world.write_count()

    again = await plane.submit(proposal, **submit)

    assert again.status is ActionStatus.CANCELLED
    assert await crm_world.write_count() == before
