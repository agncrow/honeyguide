"""The stages every proposal goes through: validate, preview, decide, reserve, execute, verify."""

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
    PolicyInput,
    RulePolicy,
    SimulatedCrm,
    Write,
)
from honeyguide.core import ActionOrigin, ActionProposal, ActionStatus, PolicyDecision, RiskClass, Scope
from honeyguide.core.clock import FakeClock
from honeyguide.core.db import Database
from honeyguide.core.errors import (
    ConfigurationError,
    NotFoundError,
    TenantIsolationError,
    ValidationFailedError,
)
from honeyguide.core.ids import stable_id

PlaneFactory = Callable[..., Awaitable[ActionPlane]]


class Anything(BaseModel):
    lead_id: str
    value: Any = None


class RealCrm(SimulatedCrm):
    """A connector that is not marked as simulated, like one for a production system."""

    simulated = False


async def stages(plane: ActionPlane, action_id: str) -> list[str]:
    return [event.stage for event in await plane.history(action_id)]


# -- the path of an allowed write ------------------------------------------------------------------


async def test_an_allowed_write_is_applied_once_verified_and_recorded(
    plane: ActionPlane, world: SimulatedCrm, scope: Scope, fake_clock: FakeClock
) -> None:
    result = await plane.propose(
        "lead.set_rating",
        {"lead_id": "L1", "rating": "hot"},
        scope=scope,
        idempotency_key="rate-L1",
        rationale="They asked for pricing.",
    )

    assert result.status is ActionStatus.SUCCEEDED and result.ok
    assert result.diff is not None
    assert result.diff.describe() == "update Lead/L1 (Rating: 'cold' -> 'hot')"
    assert result.diff.record_version == "1"
    assert result.receipt is not None and result.receipt.version == "2"
    assert result.attempts == 1

    lead = await world.get("tenant-a", "Lead", "L1")
    assert lead is not None and lead.fields["Rating"] == "hot"
    writes = await world.writes("tenant-a", "Lead", "L1")
    assert [(w.changes, w.idempotency_key, w.version_before) for w in writes] == [
        ({"Rating": "hot"}, result.action_id, 1)
    ]

    record = await plane.get(result.action_id, scope=scope)
    assert record.state is ActionState.SUCCEEDED
    assert record.idempotency_key == result.action_id
    assert record.record_id == "L1" and record.connector == "crm" and record.object_type == "Lead"
    assert record.wrote_at == fake_clock.now() and record.completed_at == fake_clock.now()
    assert record.claim_owner is None and record.claim_expires_at is None
    assert record.proposal.rationale == "They asked for pricing."
    assert await stages(plane, result.action_id) == [
        "proposed",
        "validated",
        "previewed",
        "decided",
        "ready",
        "reserved",
        "executing",
        "written",
        "verified",
    ]


async def test_proposing_the_same_intent_again_returns_the_result_and_writes_nothing(
    plane: ActionPlane, world: SimulatedCrm, scope: Scope
) -> None:
    params = {"lead_id": "L1", "rating": "hot"}
    first = await plane.propose("lead.set_rating", params, scope=scope, idempotency_key="rate-L1")
    again = await plane.propose("lead.set_rating", params, scope=scope, idempotency_key="rate-L1")

    assert again.action_id == first.action_id
    assert again.status is ActionStatus.SUCCEEDED
    assert again.receipt == first.receipt
    assert await world.write_count("tenant-a", "Lead", "L1") == 1
    assert len(await stages(plane, first.action_id)) == 9


async def test_an_action_id_cannot_be_reused_for_a_different_request(
    plane: ActionPlane, scope: Scope
) -> None:
    await plane.propose(
        "lead.set_rating", {"lead_id": "L1", "rating": "hot"}, scope=scope, idempotency_key="k"
    )
    with pytest.raises(ValidationFailedError, match="must identify one intent"):
        await plane.propose(
            "lead.set_rating", {"lead_id": "L1", "rating": "warm"}, scope=scope, idempotency_key="k"
        )


async def test_the_same_key_is_a_different_action_for_another_tenant(
    plane: ActionPlane, world: SimulatedCrm, scope: Scope
) -> None:
    other = Scope.system("tenant-b")
    params = {"lead_id": "L1", "owner_id": "u1"}
    ours = await plane.propose("lead.assign_owner", params, scope=scope, idempotency_key="k")
    theirs = await plane.propose("lead.assign_owner", params, scope=other, idempotency_key="k")

    assert ours.action_id != theirs.action_id
    assert ours.status is theirs.status is ActionStatus.SUCCEEDED
    assert await world.write_count("tenant-a") == 1
    assert await world.write_count("tenant-b") == 1


async def test_an_action_of_another_tenant_cannot_be_continued_or_read(
    plane: ActionPlane, scope: Scope
) -> None:
    proposal = ActionProposal(action="lead.set_rating", params={"lead_id": "L1", "rating": "hot"})
    action_id = stable_id("act", "shared-id")
    await plane.submit(proposal, scope=scope, action_id=action_id, origin=ActionOrigin())
    intruder = Scope.system("tenant-b")

    with pytest.raises(TenantIsolationError):
        await plane.submit(proposal, scope=intruder, action_id=action_id, origin=ActionOrigin())
    with pytest.raises(NotFoundError):
        await plane.get(action_id, scope=intruder)
    with pytest.raises(NotFoundError):
        await plane.history(action_id, scope=intruder)
    assert await plane.list_actions(scope=intruder) == []
    assert [r.action_id for r in await plane.list_actions(scope=scope)] == [action_id]


async def test_stage_events_are_passed_to_the_caller(plane: ActionPlane, scope: Scope) -> None:
    seen: list[tuple[str, str]] = []

    async def emit(stage: str, data: Mapping[str, Any]) -> None:
        seen.append((stage, str(data["state"])))

    proposal = ActionProposal(action="lead.set_rating", params={"lead_id": "L1", "rating": "hot"})
    origin = ActionOrigin(run_id="run-1", workflow="routing", node="assigner", visit="v1", call_seq=0)
    result = await plane.submit(proposal, scope=scope, action_id="act_1", origin=origin, emit=emit)

    assert result.status is ActionStatus.SUCCEEDED
    assert seen == [
        ("proposed", "proposed"),
        ("validated", "proposed"),
        ("previewed", "proposed"),
        ("decided", "proposed"),
        ("ready", "ready"),
        ("reserved", "reserved"),
        ("executing", "executing"),
        ("written", "written"),
        ("verified", "succeeded"),
    ]
    record = await plane.get("act_1")
    assert (record.run_id, record.workflow, record.origin.node) == ("run-1", "routing", "assigner")


async def test_actions_are_listed_by_state_run_and_name(plane: ActionPlane, scope: Scope) -> None:
    await plane.propose(
        "lead.set_rating", {"lead_id": "L1", "rating": "hot"}, scope=scope, idempotency_key="a"
    )
    await plane.propose("lead.purge", {"lead_id": "L2"}, scope=scope, idempotency_key="b")
    proposal = ActionProposal(action="lead.set_rating", params={"lead_id": "L2", "rating": "cold"})
    await plane.submit(proposal, scope=scope, action_id="act_run", origin=ActionOrigin(run_id="run-9"))

    assert len(await plane.list_actions(scope=scope)) == 3
    assert [r.action for r in await plane.list_actions(scope=scope, state="denied")] == ["lead.purge"]
    assert [r.action_id for r in await plane.list_actions(scope=scope, run_id="run-9")] == ["act_run"]
    assert len(await plane.list_actions(scope=scope, action="lead.set_rating")) == 2
    assert len(await plane.list_actions(scope=scope, limit=1)) == 1


async def test_an_action_is_described_as_a_tool_for_a_model(plane: ActionPlane) -> None:
    description = plane.describe("lead.assign_owner")

    assert description.description == "Assign the lead to a sales rep."
    assert description.risk is RiskClass.MEDIUM
    assert description.parameters["required"] == ["lead_id", "owner_id"]
    assert description.tool_name() == "propose_lead__assign_owner"
    with pytest.raises(NotFoundError, match=r"registered: lead\.assign_owner"):
        plane.describe("lead.unknown")


# -- validation --------------------------------------------------------------------------------------


async def test_an_unknown_action_is_invalid(plane: ActionPlane, world: SimulatedCrm, scope: Scope) -> None:
    result = await plane.propose("lead.delete", {"lead_id": "L1"}, scope=scope, idempotency_key="k")

    assert result.status is ActionStatus.INVALID
    assert "no action named 'lead.delete' is registered" in result.reasons[0]
    assert "lead.assign_owner" in result.reasons[0]
    assert await world.write_count() == 0


async def test_parameters_that_do_not_match_the_schema_are_invalid(plane: ActionPlane, scope: Scope) -> None:
    result = await plane.propose(
        "lead.assign_owner", {"lead_id": "L1", "owner": "u1"}, scope=scope, idempotency_key="k"
    )

    assert result.status is ActionStatus.INVALID
    assert result.reasons == ["invalid parameters: owner_id: Field required"]


@pytest.mark.parametrize(
    ("field", "value", "problem"),
    [
        ("Rating", "boiling", "'boiling' is not a valid value for Lead.Rating"),
        ("Score", "high", "Lead.Score must be a number"),
        ("Score", True, "Lead.Score must be a number"),
        ("RoutingReason", "x" * 256, "Lead.RoutingReason is longer than 255 characters"),
        ("RoutingReason", 7, "Lead.RoutingReason must be a string"),
        ("Email", "a@b.example", "Lead.Email is not writable"),
        ("Nickname", "Bob", "Lead has no field 'Nickname'"),
    ],
)
async def test_values_the_target_would_reject_are_caught_before_the_write(
    make_plane: PlaneFactory, world: SimulatedCrm, scope: Scope, field: str, value: Any, problem: str
) -> None:
    registry = ActionRegistry()

    @registry.action("lead.set_anything", connector="crm", object_type="Lead")
    def set_anything(p: Anything) -> Write:
        return Write.update(p.lead_id, {field: p.value})

    plane = await make_plane(registry=registry)
    result = await plane.propose(
        "lead.set_anything", {"lead_id": "L1", "value": value}, scope=scope, idempotency_key="k"
    )

    assert result.status is ActionStatus.INVALID
    assert result.reasons == [problem]
    assert await world.write_count() == 0


async def test_a_field_outside_the_actions_allowlist_is_invalid(
    make_plane: PlaneFactory, world: SimulatedCrm, scope: Scope
) -> None:
    registry = ActionRegistry()

    @registry.action("lead.set_rating", connector="crm", object_type="Lead", fields=["Rating"])
    def set_rating(p: Anything) -> Write:
        return Write.update(p.lead_id, {"Rating": "hot", "OwnerId": p.value})

    plane = await make_plane(registry=registry)
    result = await plane.propose(
        "lead.set_rating", {"lead_id": "L1", "value": "u1"}, scope=scope, idempotency_key="k"
    )

    assert result.status is ActionStatus.INVALID
    assert result.reasons == ["field 'OwnerId' is not on this action's allowlist"]
    assert await world.write_count() == 0


async def test_an_action_that_asks_for_nothing_or_names_no_record_is_invalid(
    make_plane: PlaneFactory, scope: Scope
) -> None:
    registry = ActionRegistry()

    @registry.action("lead.nothing", connector="crm", object_type="Lead")
    def nothing(p: Anything) -> Write:
        return Write.update("", {})

    plane = await make_plane(registry=registry)
    result = await plane.propose("lead.nothing", {"lead_id": "L1"}, scope=scope, idempotency_key="k")

    assert result.status is ActionStatus.INVALID
    assert result.reasons == ["an update needs a record id", "the action asks for no field changes"]


async def test_a_record_that_does_not_exist_is_invalid(plane: ActionPlane, scope: Scope) -> None:
    result = await plane.propose(
        "lead.set_rating", {"lead_id": "L404", "rating": "hot"}, scope=scope, idempotency_key="k"
    )

    assert result.status is ActionStatus.INVALID
    assert result.reasons[0].startswith("the record does not exist")


async def test_a_record_of_another_tenant_does_not_exist_for_this_one(
    plane: ActionPlane, world: SimulatedCrm, scope: Scope
) -> None:
    await world.seed("tenant-b", "Lead", "L-b-only", {"Rating": "cold"})

    result = await plane.propose(
        "lead.set_rating", {"lead_id": "L-b-only", "rating": "hot"}, scope=scope, idempotency_key="k"
    )

    assert result.status is ActionStatus.INVALID
    theirs = await world.get("tenant-b", "Lead", "L-b-only")
    assert theirs is not None and theirs.fields["Rating"] == "cold"


async def test_an_unconfigured_connector_is_invalid(make_plane: PlaneFactory, scope: Scope) -> None:
    plane = await make_plane(connectors={})
    result = await plane.propose(
        "lead.set_rating", {"lead_id": "L1", "rating": "hot"}, scope=scope, idempotency_key="k"
    )

    assert result.status is ActionStatus.INVALID
    assert result.reasons == ["no connector named 'crm' is configured (configured: none)"]


async def test_an_action_whose_planning_fails_is_invalid(make_plane: PlaneFactory, scope: Scope) -> None:
    registry = ActionRegistry()

    @registry.action("lead.broken", connector="crm", object_type="Lead")
    def broken(p: Anything) -> Write:
        raise KeyError("segment")

    @registry.action("lead.sloppy", connector="crm", object_type="Lead")
    def sloppy(p: Anything) -> Write:
        return {"Rating": "hot"}  # type: ignore[return-value]

    plane = await make_plane(registry=registry)
    result = await plane.propose("lead.broken", {"lead_id": "L1"}, scope=scope, idempotency_key="k")

    assert result.status is ActionStatus.INVALID
    assert result.reasons == ["the action could not plan its write: KeyError: 'segment'"]
    with pytest.raises(ConfigurationError, match=r"must return Write\.update"):
        await plane.propose("lead.sloppy", {"lead_id": "L1"}, scope=scope, idempotency_key="k2")


async def test_a_record_that_already_has_the_values_is_a_noop(
    plane: ActionPlane, world: SimulatedCrm, scope: Scope
) -> None:
    result = await plane.propose(
        "lead.set_rating", {"lead_id": "L2", "rating": "warm"}, scope=scope, idempotency_key="k"
    )

    assert result.status is ActionStatus.NOOP and result.ok
    assert result.reasons == ["the record already has these values"]
    assert result.diff is not None and result.diff.is_empty
    assert await world.write_count() == 0
    assert await stages(plane, result.action_id) == ["proposed", "validated", "noop"]


async def test_only_the_fields_that_differ_are_written(
    plane: ActionPlane, world: SimulatedCrm, scope: Scope
) -> None:
    await world.human_edit("tenant-a", "Lead", "L1", {"Status": "qualified", "RoutingReason": "fit"})

    result = await plane.propose(
        "lead.qualify",
        {"lead_id": "L1", "status": "qualified", "score": 80, "reason": "fit"},
        scope=scope,
        idempotency_key="k",
    )

    assert result.status is ActionStatus.SUCCEEDED
    assert result.diff is not None and result.diff.after_values() == {"Score": 80}
    assert result.diff.before_values() == {"Score": 10}
    writes = await world.writes("tenant-a", "Lead", "L1")
    assert [w.changes for w in writes] == [{"Score": 80}]


# -- invariants ----------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("lead", "owner", "problem"),
    [
        ("L1", "u3", "the new owner must be an active user"),
        ("L1", "u404", "the new owner must be an active user"),
        ("L3", "u1", "a converted lead cannot be reassigned"),
    ],
)
async def test_a_write_that_breaks_a_business_invariant_is_invalid(
    plane: ActionPlane, world: SimulatedCrm, scope: Scope, lead: str, owner: str, problem: str
) -> None:
    result = await plane.propose(
        "lead.assign_owner", {"lead_id": lead, "owner_id": owner}, scope=scope, idempotency_key="k"
    )

    assert result.status is ActionStatus.INVALID
    assert result.reasons == [problem]
    assert result.diff is not None and result.diff.after_values() == {"OwnerId": owner}
    assert await world.write_count() == 0


async def test_an_invariant_that_cannot_be_evaluated_does_not_pass(
    make_plane: PlaneFactory, registry: ActionRegistry, world: SimulatedCrm, scope: Scope
) -> None:
    @registry.get("lead.set_rating").invariant
    def explodes(check: Check[Any]) -> str | None:
        raise ZeroDivisionError

    plane = await make_plane()
    result = await plane.propose(
        "lead.set_rating", {"lead_id": "L1", "rating": "hot"}, scope=scope, idempotency_key="k"
    )

    assert result.status is ActionStatus.INVALID
    assert result.reasons == ["invariant explodes could not be evaluated: ZeroDivisionError"]
    assert await world.write_count() == 0


# -- policy ----------------------------------------------------------------------------------------------


async def test_a_denied_action_writes_nothing_and_says_why(
    plane: ActionPlane, world: SimulatedCrm, scope: Scope
) -> None:
    result = await plane.propose("lead.purge", {"lead_id": "L1"}, scope=scope, idempotency_key="k")

    assert result.status is ActionStatus.DENIED and not result.ok
    assert result.reasons == ["critical actions are not automated"]
    assert result.decision is not None and result.decision.rule_ids == ["critical-risk"]
    assert await world.write_count() == 0
    assert await stages(plane, result.action_id) == [
        "proposed",
        "validated",
        "previewed",
        "decided",
        "denied",
    ]


async def test_policy_sees_the_diff_the_record_the_origin_and_the_blast_radius(
    make_plane: PlaneFactory, scope: Scope, fake_clock: FakeClock
) -> None:
    seen: list[PolicyInput] = []
    policy = RulePolicy()
    policy.allow("look", when=lambda request: seen.append(request) is None)
    plane = await make_plane(policy=policy)
    origin = ActionOrigin(run_id="run-1", workflow="routing")

    for number, rating in enumerate(["hot", "warm"]):
        proposal = ActionProposal(action="lead.set_rating", params={"lead_id": "L1", "rating": rating})
        await plane.submit(proposal, scope=scope, action_id=f"act_{number}", origin=origin)

    first, second = seen
    assert first.tenant_id == "tenant-a" and first.principal.id == "system"
    assert (first.action, first.risk, first.connector, first.object_type) == (
        "lead.set_rating",
        RiskClass.LOW,
        "crm",
        "Lead",
    )
    assert (first.record_id, first.operation) == ("L1", "update")
    assert first.changed_fields() == {"Rating"}
    assert first.record["Company"] == "Acme" and first.record["Rating"] == "cold"
    assert first.params == {"lead_id": "L1", "rating": "hot"}
    assert first.origin.run_id == "run-1" and first.now == fake_clock.now()
    assert first.blast_radius == {"tenant_last_hour": 0, "workflow_last_hour": 0, "run": 0}
    assert second.blast_radius == {"tenant_last_hour": 1, "workflow_last_hour": 1, "run": 1}
    assert second.record["Rating"] == "hot"


async def test_a_policy_engine_that_fails_denies(
    make_plane: PlaneFactory, world: SimulatedCrm, scope: Scope
) -> None:
    class Broken:
        name = "broken"

        async def decide(self, request: PolicyInput) -> PolicyDecision:
            raise ConnectionError("policy service is down")

    plane = await make_plane(policy=Broken())
    result = await plane.propose(
        "lead.set_rating", {"lead_id": "L1", "rating": "hot"}, scope=scope, idempotency_key="k"
    )

    assert result.status is ActionStatus.DENIED
    assert result.reasons == ["the policy engine failed: ConnectionError"]
    assert result.decision is not None and result.decision.engine == "broken"
    assert await world.write_count() == 0


# -- shadow, eval and replay -----------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("action", "params", "verdict"),
    [
        ("lead.set_rating", {"lead_id": "L1", "rating": "hot"}, "shadow mode: would be written"),
        ("lead.move_region", {"lead_id": "L1", "region": "apac"}, "shadow mode: would need approval"),
        ("lead.purge", {"lead_id": "L1"}, "shadow mode: would be denied"),
    ],
)
async def test_shadow_mode_records_what_would_happen_and_writes_nothing(
    plane: ActionPlane, world: SimulatedCrm, scope: Scope, action: str, params: dict[str, Any], verdict: str
) -> None:
    result = await plane.propose(action, params, scope=scope, idempotency_key="k", mode="shadow")

    assert result.status is ActionStatus.SHADOWED and result.shadow and result.ok
    assert result.reasons[0] == verdict
    assert result.diff is not None and not result.diff.is_empty
    assert result.decision is not None
    assert await world.write_count() == 0
    assert (await plane.approvals.list_requests(tenant_id="tenant-a", status=None)) == []


async def test_shadow_mode_can_be_set_for_the_plane_or_for_single_tenants(
    make_plane: PlaneFactory, world: SimulatedCrm, scope: Scope
) -> None:
    params = {"lead_id": "L1", "rating": "hot"}
    everyone = await make_plane(settings=PlaneSettings(shadow=True))
    result = await everyone.propose("lead.set_rating", params, scope=scope, idempotency_key="k1")
    assert result.status is ActionStatus.SHADOWED

    one_tenant = await make_plane(settings=PlaneSettings(shadow_tenants=frozenset({"tenant-b"})))
    params_b = {"lead_id": "L1", "owner_id": "u1"}
    theirs = await one_tenant.propose(
        "lead.assign_owner", params_b, scope=Scope.system("tenant-b"), idempotency_key="k2"
    )
    ours = await one_tenant.propose("lead.set_rating", params, scope=scope, idempotency_key="k3")
    assert theirs.status is ActionStatus.SHADOWED
    assert ours.status is ActionStatus.SUCCEEDED
    assert await world.write_count("tenant-b") == 0


@pytest.mark.parametrize("mode", ["eval", "replay"])
async def test_eval_and_replay_runs_write_to_simulated_systems_only(
    db: Database,
    make_plane: PlaneFactory,
    world: SimulatedCrm,
    fake_clock: FakeClock,
    scope: Scope,
    mode: Any,
) -> None:
    params = {"lead_id": "L1", "rating": "hot"}
    simulated = await make_plane()
    result = await simulated.propose("lead.set_rating", params, scope=scope, idempotency_key="k1", mode=mode)
    assert result.status is ActionStatus.SUCCEEDED

    real = RealCrm(db, clock=fake_clock)
    production = await make_plane(connectors={"crm": real})
    params = {"lead_id": "L1", "rating": "warm"}
    result = await production.propose("lead.set_rating", params, scope=scope, idempotency_key="k2", mode=mode)
    assert result.status is ActionStatus.SHADOWED
    assert await world.write_count() == 1

    allowed = await make_plane(connectors={"crm": real}, settings=PlaneSettings(writes_in_eval=True))
    result = await allowed.propose("lead.set_rating", params, scope=scope, idempotency_key="k3", mode=mode)
    assert result.status is ActionStatus.SUCCEEDED


# -- creates ---------------------------------------------------------------------------------------------


async def test_a_record_is_created_once(plane: ActionPlane, world: SimulatedCrm, scope: Scope) -> None:
    params = {"subject": "Call Acme", "owner_id": "u1", "who_id": "L1", "task_id": "T1"}
    result = await plane.propose("task.create", params, scope=scope, idempotency_key="task-L1")
    again = await plane.propose("task.create", params, scope=scope, idempotency_key="task-L1")

    assert result.status is ActionStatus.SUCCEEDED and again.status is ActionStatus.SUCCEEDED
    assert result.receipt is not None and result.receipt.created and result.receipt.id == "T1"
    assert result.diff is not None and result.diff.operation == "create"
    assert result.diff.describe() == (
        "create Task (OwnerId='u1', Status='open', Subject='Call Acme', WhoId='L1')"
    )
    task = await world.get("tenant-a", "Task", "T1")
    assert task is not None and task.fields["Subject"] == "Call Acme"
    assert await world.write_count("tenant-a", "Task") == 1


async def test_a_created_record_gets_the_id_the_target_chose(
    plane: ActionPlane, world: SimulatedCrm, scope: Scope
) -> None:
    params = {"subject": "Call Acme", "owner_id": "u1", "who_id": "L1"}
    result = await plane.propose("task.create", params, scope=scope, idempotency_key="k")

    assert result.status is ActionStatus.SUCCEEDED
    assert result.receipt is not None and result.receipt.id.startswith("task_")
    record = await plane.get(result.action_id)
    assert record.record_id == result.receipt.id and record.operation == "create"
    assert await world.get("tenant-a", "Task", result.receipt.id) is not None


async def test_a_create_that_misses_a_required_field_is_invalid(
    make_plane: PlaneFactory, world: SimulatedCrm, scope: Scope
) -> None:
    registry = ActionRegistry()

    @registry.action("task.create", connector="crm", object_type="Task")
    def create(p: Anything) -> Write:
        return Write.create({"OwnerId": "u1"})

    plane = await make_plane(registry=registry)
    result = await plane.propose("task.create", {"lead_id": "L1"}, scope=scope, idempotency_key="k")

    assert result.status is ActionStatus.INVALID
    assert result.reasons == ["Task.Subject is required"]
    assert await world.write_count() == 0


# -- verification ----------------------------------------------------------------------------------------


async def test_verification_can_be_turned_off(make_plane: PlaneFactory, scope: Scope) -> None:
    plane = await make_plane(settings=PlaneSettings(verify=False))
    result = await plane.propose(
        "lead.set_rating", {"lead_id": "L1", "rating": "hot"}, scope=scope, idempotency_key="k"
    )

    assert result.status is ActionStatus.SUCCEEDED
    events = await plane.history(result.action_id)
    assert events[-1].stage == "succeeded" and events[-1].data["verified"] is False


async def test_a_write_the_target_only_half_applied_needs_a_human(
    plane: ActionPlane, world: SimulatedCrm, scope: Scope
) -> None:
    await world.inject("partial_failure", operation="update", fields=["Status"])

    result = await plane.propose(
        "lead.qualify",
        {"lead_id": "L1", "status": "qualified", "score": 80, "reason": "fit"},
        scope=scope,
        idempotency_key="k",
    )

    assert result.status is ActionStatus.NEEDS_HUMAN
    assert result.reasons == [
        "the target acknowledged the write but these fields do not hold it: RoutingReason, Score"
    ]
    lead = await world.get("tenant-a", "Lead", "L1")
    assert lead is not None and lead.fields["Status"] == "qualified" and lead.fields["Score"] == 10


async def test_a_change_made_by_someone_else_right_after_the_write_is_not_a_failure(
    make_plane: PlaneFactory, world: SimulatedCrm, scope: Scope
) -> None:
    class EditedAfterwards(SimulatedCrm):
        async def update(self, *args: Any, **kwargs: Any) -> Any:
            receipt = await super().update(*args, **kwargs)
            await self.human_edit("tenant-a", "Lead", "L1", {"Rating": "cold"})
            return receipt

    crm = EditedAfterwards(world.db, clock=world.clock)
    plane = await make_plane(connectors={"crm": crm})
    result = await plane.propose(
        "lead.set_rating", {"lead_id": "L1", "rating": "hot"}, scope=scope, idempotency_key="k"
    )

    assert result.status is ActionStatus.SUCCEEDED
    assert result.reasons == ["written; changed again afterwards by someone else: Rating"]


async def test_a_failed_read_back_does_not_undo_an_acknowledged_write(
    plane: ActionPlane, world: SimulatedCrm, scope: Scope
) -> None:
    class ReadsFailAfterTheWrite(SimulatedCrm):
        wrote = False

        async def update(self, *args: Any, **kwargs: Any) -> Any:
            receipt = await super().update(*args, **kwargs)
            self.wrote = True
            return receipt

        async def read(self, *args: Any, **kwargs: Any) -> Any:
            if self.wrote:
                raise ConnectionError("connection reset")
            return await super().read(*args, **kwargs)

    plane.connectors["crm"] = ReadsFailAfterTheWrite(world.db, clock=world.clock)
    result = await plane.propose(
        "lead.set_rating", {"lead_id": "L1", "rating": "hot"}, scope=scope, idempotency_key="k"
    )

    assert result.status is ActionStatus.SUCCEEDED
    assert result.reasons == ["the target acknowledged the write; reading it back failed (ConnectionError)"]
    assert await world.write_count() == 1


def test_the_claim_must_outlast_the_write_timeout(db: Database, registry: ActionRegistry) -> None:
    settings = PlaneSettings(claim_seconds=10, write_timeout=10)
    with pytest.raises(ConfigurationError, match="claim_seconds must be longer"):
        ActionPlane(db, registry=registry, connectors={}, settings=settings)
