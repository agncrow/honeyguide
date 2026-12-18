"""Declaring actions: what may be written, by which action, under which rules."""

from __future__ import annotations

from typing import Any

import pytest
from pydantic import BaseModel, Field

from honeyguide.actions import ActionRegistry, ActionSpec, Check, SimulatedCrm, Write
from honeyguide.core import ActionProposal, RiskClass, Scope
from honeyguide.core.errors import ConfigurationError, NotFoundError


class Assign(BaseModel):
    lead_id: str
    owner_id: str = Field(description="Id of the user who should own the lead.")


def assign(p: Assign) -> Write:
    """Assign the lead to a sales rep.

    Use this once the lead is qualified.
    """
    return Write.update(p.lead_id, {"OwnerId": p.owner_id})


async def assign_later(p: Assign) -> Write:
    return Write.update(p.lead_id, {"OwnerId": p.owner_id})


def not_a_write(p: Assign) -> Any:
    return {"OwnerId": p.owner_id}


def test_an_action_is_declared_with_a_decorator() -> None:
    registry = ActionRegistry()
    spec = registry.action(
        "lead.assign_owner",
        connector="crm",
        object_type="Lead",
        fields=["OwnerId"],
        risk="medium",
        approvers=["role:sales-ops"],
        approval_timeout=3600,
        on_timeout="escalate",
        escalate_to=["role:manager"],
        max_attempts=2,
    )(assign)

    assert isinstance(spec, ActionSpec)
    assert (spec.name, spec.connector, spec.object_type) == ("lead.assign_owner", "crm", "Lead")
    assert spec.params_model is Assign
    assert spec.fields == frozenset({"OwnerId"})
    assert spec.risk is RiskClass.MEDIUM and spec.reversible
    assert spec.description == "Assign the lead to a sales rep.\n\nUse this once the lead is qualified."
    assert spec.approvers == ("role:sales-ops",) and spec.escalate_to == ("role:manager",)
    assert (spec.approval_timeout, spec.on_timeout, spec.max_attempts) == (3600, "escalate", 2)
    assert registry.get("lead.assign_owner") is spec and registry.find("lead.assign_owner") is spec
    assert "lead.assign_owner" in registry and len(registry) == 1 and list(registry) == [spec]


@pytest.mark.parametrize(
    ("risk", "expected"), [("high", RiskClass.HIGH), (4, RiskClass.CRITICAL), (RiskClass.LOW, RiskClass.LOW)]
)
def test_risk_is_given_as_a_name_a_number_or_a_class(risk: Any, expected: RiskClass) -> None:
    registry = ActionRegistry()
    spec = registry.action("a", connector="crm", object_type="Lead", risk=risk)(assign)
    assert spec.risk is expected


def test_the_description_can_be_given_explicitly_and_no_allowlist_means_every_writable_field() -> None:
    registry = ActionRegistry()
    spec = registry.action("a", connector="crm", object_type="Lead", description="  Reassign.  ")(assign)
    assert spec.description == "Reassign." and spec.fields is None


def test_an_action_is_described_to_a_model_by_its_parameter_schema() -> None:
    registry = ActionRegistry()
    spec = registry.action("lead.assign_owner", connector="crm", object_type="Lead", risk="medium")(assign)

    description = spec.describe()

    assert description.name == "lead.assign_owner" and description.risk is RiskClass.MEDIUM
    assert description.parameters == {
        "type": "object",
        "properties": {
            "lead_id": {"type": "string"},
            "owner_id": {"type": "string", "description": "Id of the user who should own the lead."},
        },
        "required": ["lead_id", "owner_id"],
    }
    tool = description.tool_spec()
    assert tool.name == "propose_lead__assign_owner"
    assert "checked by policy before anything is written" in tool.description


def test_an_action_name_can_be_registered_once() -> None:
    registry = ActionRegistry()
    registry.action("a", connector="crm", object_type="Lead")(assign)
    with pytest.raises(ConfigurationError, match="'a' is already registered"):
        registry.action("a", connector="crm", object_type="Lead")(assign)


def test_an_action_takes_exactly_one_pydantic_model() -> None:
    registry = ActionRegistry()

    def two(lead_id: str, owner_id: str) -> Write:
        return Write.update(lead_id, {"OwnerId": owner_id})

    def untyped(p) -> Write:  # type: ignore[no-untyped-def]
        return Write.update(p.lead_id, {})

    def plain(p: dict[str, Any]) -> Write:
        return Write.update(p["lead_id"], {})

    with pytest.raises(ConfigurationError, match="exactly one argument"):
        registry.action("two", connector="crm", object_type="Lead")(two)
    with pytest.raises(ConfigurationError, match="annotated with a pydantic model"):
        registry.action("untyped", connector="crm", object_type="Lead")(untyped)
    with pytest.raises(ConfigurationError, match="annotated with a pydantic model"):
        registry.action("plain", connector="crm", object_type="Lead")(plain)
    assert len(registry) == 0


def test_parameters_are_validated_with_readable_messages() -> None:
    spec = ActionRegistry().action("a", connector="crm", object_type="Lead")(assign)

    params, errors = spec.validate_params({"lead_id": "L1", "owner_id": "u1"})
    assert params == Assign(lead_id="L1", owner_id="u1") and errors == []

    params, errors = spec.validate_params({"lead_id": 7})
    assert params is None
    assert errors == ["lead_id: Input should be a valid string", "owner_id: Field required"]


async def test_the_plan_function_may_be_sync_or_async_and_must_return_a_write() -> None:
    registry = ActionRegistry()
    sync = registry.action("sync", connector="crm", object_type="Lead")(assign)
    later = registry.action("async", connector="crm", object_type="Lead")(assign_later)
    wrong = registry.action("wrong", connector="crm", object_type="Lead")(not_a_write)
    params = Assign(lead_id="L1", owner_id="u1")

    assert await sync.make_write(params) == Write.update("L1", {"OwnerId": "u1"})
    assert await later.make_write(params) == Write.update("L1", {"OwnerId": "u1"})
    with pytest.raises(ConfigurationError, match="not dict"):
        await wrong.make_write(params)


def test_a_lambda_without_annotations_is_not_an_action() -> None:
    with pytest.raises(ConfigurationError, match="annotated with a pydantic model"):
        ActionRegistry().action("a", connector="crm", object_type="Lead")(lambda p: Write.update("L1", {}))


def test_writes_copy_the_changes_they_are_given() -> None:
    changes = {"OwnerId": "u1"}
    update = Write.update("L1", changes)
    create = Write.create(changes, record_id="T1")
    changes["OwnerId"] = "u2"

    assert (update.operation, update.record_id, update.changes) == ("update", "L1", {"OwnerId": "u1"})
    assert (create.operation, create.record_id, create.changes) == ("create", "T1", {"OwnerId": "u1"})
    assert Write.create({"Subject": "x"}).record_id is None


def test_invariants_are_added_with_a_decorator_and_kept_in_order() -> None:
    spec = ActionRegistry().action("a", connector="crm", object_type="Lead")(assign)

    @spec.invariant
    def first(check: Check[Assign]) -> str | None:
        return None

    @spec.invariant
    async def second(check: Check[Assign]) -> str | None:
        return "no"

    assert spec.invariants == [first, second]


def test_a_batch_key_is_fixed_or_computed_from_the_proposal() -> None:
    registry = ActionRegistry()
    none = registry.action("none", connector="crm", object_type="Lead")(assign)
    fixed = registry.action("fixed", connector="crm", object_type="Lead", batch_key="reassignments")(assign)
    computed = registry.action(
        "computed", connector="crm", object_type="Lead", batch_key=lambda p: f"owner:{p.params['owner_id']}"
    )(assign)
    proposal = ActionProposal(action="computed", params={"lead_id": "L1", "owner_id": "u7"})

    assert none.batch_key_for(proposal) is None
    assert fixed.batch_key_for(proposal) == "reassignments"
    assert computed.batch_key_for(proposal) == "owner:u7"


def test_registries_can_be_combined_and_report_what_they_know() -> None:
    leads, tasks = ActionRegistry(), ActionRegistry()
    leads.action("lead.assign", connector="crm", object_type="Lead")(assign)
    tasks.action("task.assign", connector="crm", object_type="Task")(assign)
    tasks.action("a.first", connector="crm", object_type="Task")(assign)

    leads.include(tasks)

    assert leads.names() == ["a.first", "lead.assign", "task.assign"]
    assert leads.find("lead.unknown") is None and "lead.unknown" not in leads
    with pytest.raises(NotFoundError, match=r"registered: a\.first, lead\.assign, task\.assign"):
        leads.get("lead.unknown")
    with pytest.raises(ConfigurationError, match="already registered"):
        leads.include(tasks)
    with pytest.raises(NotFoundError, match="registered: none"):
        ActionRegistry().get("x")


async def test_an_invariant_can_read_and_query_the_target(world: SimulatedCrm, scope: Scope) -> None:
    lead = await world.read(scope, "Lead", "L1")
    check: Check[Assign] = Check(
        params=Assign(lead_id="L1", owner_id="u1"),
        write=Write.update("L1", {"OwnerId": "u1"}),
        record=lead,
        scope=scope,
        proposal=ActionProposal(action="a", params={}),
        connector=world,
        object_type="Lead",
    )

    owner = await check.read("User", "u1", fields=["IsActive"])
    assert owner is not None and owner.fields == {"IsActive": True}
    assert await check.read("User", "u404") is None
    active = await check.query("User", {"IsActive": True})
    assert [user.id for user in active] == ["u1", "u2"]
    assert len(await check.query("User", {"IsActive": True}, limit=1)) == 1
