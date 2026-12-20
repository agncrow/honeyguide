"""The simulated CRM: the connector contract, its safety features and the faults it can fake."""

from __future__ import annotations

import asyncio

import pytest

from honeyguide.actions import DEFAULT_OBJECTS, SimulatedCrm
from honeyguide.core import (
    ConfigurationError,
    Connector,
    ConnectorCapabilities,
    FieldSpec,
    NotFoundError,
    ObjectSpec,
    PermanentError,
    RateLimitedError,
    Scope,
    TransientError,
    TrustLevel,
    VersionConflictError,
)
from honeyguide.core.clock import FakeClock
from honeyguide.core.db import Database

A = Scope.system("tenant-a", "worker")
B = Scope.system("tenant-b", "worker")


async def other_crm(db: Database, fake_clock: FakeClock, **options: object) -> SimulatedCrm:
    crm = SimulatedCrm(db, clock=fake_clock, **options)  # type: ignore[arg-type]
    await crm.migrate()
    return crm


# -- reading ---------------------------------------------------------------------------------------------


async def test_it_is_a_connector_with_every_safety_feature_by_default(crm: SimulatedCrm) -> None:
    assert isinstance(crm, Connector)
    assert crm.name == "crm" and crm.simulated
    assert crm.capabilities == ConnectorCapabilities(
        conditional_writes=True, idempotency_keys=True, idempotency_lookup=True, version_kind="counter"
    )
    lead = crm.object_spec("Lead")
    assert lead is DEFAULT_OBJECTS["Lead"] and crm.object_spec("Opportunity") is None
    assert {"OwnerId", "Status", "Rating", "Region"} <= lead.writable_fields()
    assert "Company" not in lead.writable_fields()
    assert lead.field_trust("Description") is TrustLevel.EXTERNAL
    assert lead.field_trust("OwnerId") is TrustLevel.TENANT_VERIFIED


async def test_a_record_is_read_with_its_version_and_only_the_fields_asked_for(
    world: SimulatedCrm, fake_clock: FakeClock
) -> None:
    whole = await world.read(A, "Lead", "L1")
    part = await world.read(A, "Lead", "L1", fields=["Company", "Website"])

    assert (whole.object_type, whole.id, whole.version, whole.updated_at) == (
        "Lead",
        "L1",
        "1",
        fake_clock.now(),
    )
    assert whole.fields["Company"] == "Acme" and whole.get("OwnerId") is None
    assert part.fields == {"Company": "Acme", "Website": None} and part.version == "1"
    with pytest.raises(NotFoundError, match="no Lead with id 'L404'"):
        await world.read(A, "Lead", "L404")


async def test_a_query_matches_on_equal_fields_in_id_order(world: SimulatedCrm) -> None:
    amer = await world.query(A, "Lead", {"Region": "amer"})
    one = await world.query(A, "Lead", {"Region": "amer"}, limit=1, fields=["Company"])
    both = await world.query(A, "Lead", {"Region": "amer", "Status": "converted"})

    assert [record.id for record in amer] == ["L2", "L3"]
    assert [(record.id, record.fields) for record in one] == [("L2", {"Company": "Globex"})]
    assert [record.id for record in both] == ["L3"]
    assert [record.id for record in await world.query(A, "Lead", {})] == ["L1", "L2", "L3"]
    assert await world.query(A, "Lead", {"Region": "apac"}) == []
    with pytest.raises(PermanentError, match="unknown object type 'Opportunity'"):
        await world.query(A, "Opportunity", {})


async def test_tenants_do_not_see_each_others_records(world: SimulatedCrm) -> None:
    assert (await world.read(A, "Lead", "L1")).get("Company") == "Acme"
    assert (await world.read(B, "Lead", "L1")).get("Company") == "Other"
    assert [record.id for record in await world.query(B, "Lead", {})] == ["L1"]
    with pytest.raises(NotFoundError):
        await world.read(B, "Lead", "L2")

    await world.update(B, "Lead", "L1", {"Rating": "hot"})

    assert (await world.read(A, "Lead", "L1")).get("Rating") == "cold"
    assert await world.write_count("tenant-a") == 0 and await world.write_count("tenant-b") == 1
    with pytest.raises(PermanentError, match="refers to a User that does not exist"):
        await world.update(B, "Lead", "L1", {"OwnerId": "u2"})  # u2 exists only in tenant-a


async def test_two_simulated_systems_share_a_database_without_sharing_records(
    db: Database, world: SimulatedCrm, fake_clock: FakeClock
) -> None:
    erp = await other_crm(db, fake_clock, name="erp")
    await erp.seed("tenant-a", "Lead", "L1", {"Company": "Elsewhere"})
    await erp.inject("transient_error")

    assert (await world.read(A, "Lead", "L1")).get("Company") == "Acme"  # erp's fault is not ours
    await world.update(A, "Lead", "L1", {"Rating": "hot"})
    assert await erp.write_count() == 0 and len(await erp.faults()) == 1


# -- writing ---------------------------------------------------------------------------------------------


async def test_an_update_changes_the_fields_bumps_the_version_and_is_audited(
    world: SimulatedCrm, fake_clock: FakeClock
) -> None:
    fake_clock.advance(5)

    receipt = await world.update(A, "Lead", "L1", {"OwnerId": "u1", "Rating": "hot"})

    assert (receipt.object_type, receipt.id, receipt.version) == ("Lead", "L1", "2")
    assert receipt.changed_fields == ["OwnerId", "Rating"]
    assert not receipt.created and not receipt.idempotent_replay
    after = await world.read(A, "Lead", "L1")
    assert (after.version, after.get("OwnerId"), after.get("Rating"), after.get("Company")) == (
        "2",
        "u1",
        "hot",
        "Acme",
    )
    assert after.updated_at == fake_clock.now()
    (write,) = await world.writes("tenant-a", "Lead", "L1")
    assert (write.operation, write.changes, write.version_before, write.version_after) == (
        "update",
        {"OwnerId": "u1", "Rating": "hot"},
        1,
        2,
    )
    assert (write.actor, write.replay, write.idempotency_key, write.ts) == (
        "api:worker",
        False,
        None,
        fake_clock.now(),
    )


async def test_a_conditional_write_is_refused_when_the_record_has_moved_on(world: SimulatedCrm) -> None:
    await world.human_edit("tenant-a", "Lead", "L1", {"Rating": "warm"})

    with pytest.raises(VersionConflictError, match="Lead/L1 is at version 2, not 1") as refused:
        await world.update(A, "Lead", "L1", {"Rating": "hot"}, expected_version="1")

    assert (refused.value.expected, refused.value.actual) == ("1", "2")
    assert (await world.read(A, "Lead", "L1")).get("Rating") == "warm"
    assert await world.write_count() == 0
    assert (await world.update(A, "Lead", "L1", {"Rating": "hot"}, expected_version="2")).version == "3"
    assert (await world.update(A, "Lead", "L1", {"Rating": "cold"})).version == "4"  # unconditional


async def test_of_two_conditional_writes_at_the_same_moment_one_wins(world: SimulatedCrm) -> None:
    results = await asyncio.gather(
        world.update(A, "Lead", "L1", {"Rating": "hot"}, expected_version="1"),
        world.update(A, "Lead", "L1", {"Rating": "warm"}, expected_version="1"),
        return_exceptions=True,
    )

    assert sorted(type(result).__name__ for result in results) == ["VersionConflictError", "WriteReceipt"]
    assert await world.write_count("tenant-a", "Lead", "L1") == 1


async def test_a_repeated_idempotency_key_returns_the_first_receipt_and_changes_nothing(
    world: SimulatedCrm,
) -> None:
    first = await world.update(A, "Lead", "L1", {"Rating": "hot"}, idempotency_key="key-1")
    await world.human_edit("tenant-a", "Lead", "L1", {"Rating": "warm"})

    again = await world.update(
        A, "Lead", "L1", {"Rating": "hot"}, idempotency_key="key-1", expected_version="1"
    )

    assert again == first.model_copy(update={"idempotent_replay": True})
    assert (await world.read(A, "Lead", "L1")).get("Rating") == "warm"  # the replay did not write
    assert await world.write_count("tenant-a", "Lead", "L1") == 1
    replays = [w for w in await world.writes("tenant-a", include_replays=True) if w.replay]
    assert [(w.idempotency_key, w.version_after) for w in replays] == [("key-1", 0)]
    assert await world.find_by_idempotency_key(A, "key-1") == first
    assert await world.find_by_idempotency_key(A, "key-2") is None
    assert await world.find_by_idempotency_key(B, "key-1") is None  # keys are per tenant


async def test_two_writes_with_one_key_at_the_same_moment_are_applied_once(world: SimulatedCrm) -> None:
    receipts = await asyncio.gather(
        *(world.update(A, "Lead", "L1", {"Rating": "hot"}, idempotency_key="key-1") for _ in range(4))
    )

    assert sorted(receipt.idempotent_replay for receipt in receipts) == [False, True, True, True]
    assert {receipt.version for receipt in receipts} == {"2"}
    assert await world.write_count("tenant-a", "Lead", "L1") == 1


async def test_a_failed_write_does_not_use_up_its_idempotency_key(world: SimulatedCrm) -> None:
    with pytest.raises(PermanentError):
        await world.update(A, "Lead", "L1", {"Rating": "tepid"}, idempotency_key="key-1")

    receipt = await world.update(A, "Lead", "L1", {"Rating": "hot"}, idempotency_key="key-1")

    assert not receipt.idempotent_replay and (await world.read(A, "Lead", "L1")).get("Rating") == "hot"


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        ({"Nickname": "x"}, "no such field 'Nickname' on Lead"),
        ({"Company": "Acme Ltd"}, r"field Lead\.Company is not writable"),
        ({"Rating": "tepid"}, r"'tepid' is not a valid value for Lead\.Rating"),
        ({"Score": "high"}, r"Lead\.Score must be a number"),
        ({"Score": True}, r"Lead\.Score must be a number"),
        ({"RoutingReason": 7}, r"Lead\.RoutingReason must be a string"),
        ({"RoutingReason": "x" * 256}, r"Lead\.RoutingReason is longer than 255 characters"),
        ({"OwnerId": "u404"}, r"Lead\.OwnerId refers to a User that does not exist"),
    ],
)
async def test_a_write_the_schema_does_not_allow_is_rejected_whole(
    world: SimulatedCrm, changes: dict[str, object], message: str
) -> None:
    with pytest.raises(PermanentError, match=message):
        await world.update(A, "Lead", "L1", {"Rating": "hot", **changes})

    assert (await world.read(A, "Lead", "L1")).get("Rating") == "cold"
    assert await world.write_count() == 0


async def test_other_reasons_a_write_is_rejected(
    db: Database, world: SimulatedCrm, fake_clock: FakeClock
) -> None:
    with pytest.raises(NotFoundError, match="no Lead with id 'L404'"):
        await world.update(A, "Lead", "L404", {"Rating": "hot"})
    with pytest.raises(PermanentError, match="unknown object type 'Opportunity'"):
        await world.update(A, "Opportunity", "O1", {"Stage": "won"})
    await world.update(A, "Lead", "L2", {"OwnerId": None, "Score": 12.5})  # clearing a field is allowed

    booleans = ObjectSpec.of("Flag", FieldSpec(name="On", type="boolean", writable=True, required=True))
    flags = await other_crm(db, fake_clock, name="flags", objects={"Flag": booleans})
    await flags.seed("tenant-a", "Flag", "F1", {"On": False})
    with pytest.raises(PermanentError, match=r"Flag\.On must be true or false"):
        await flags.update(A, "Flag", "F1", {"On": "yes"})
    with pytest.raises(PermanentError, match=r"Flag\.On is required"):
        await flags.update(A, "Flag", "F1", {"On": None})
    assert (await flags.update(A, "Flag", "F1", {"On": True})).version == "2"


async def test_references_are_not_checked_when_that_is_switched_off(
    db: Database, world: SimulatedCrm, fake_clock: FakeClock
) -> None:
    loose = await other_crm(db, fake_clock, enforce_references=False)

    await loose.update(A, "Lead", "L1", {"OwnerId": "u404"})

    assert (await loose.read(A, "Lead", "L1")).get("OwnerId") == "u404"


async def test_a_delete_removes_the_record_and_the_audit_log_keeps_what_it_held(
    world: SimulatedCrm,
) -> None:
    receipt = await world.delete(A, "Lead", "L2", expected_version="1", idempotency_key="key-1")

    assert (receipt.object_type, receipt.id, receipt.version) == ("Lead", "L2", "")
    assert await world.get("tenant-a", "Lead", "L2") is None
    with pytest.raises(NotFoundError):
        await world.read(A, "Lead", "L2")
    (write,) = await world.writes("tenant-a", "Lead", "L2")
    assert (write.operation, write.changes["Company"], write.version_before, write.version_after) == (
        "delete",
        "Globex",
        1,
        0,
    )
    again = await world.delete(A, "Lead", "L2", idempotency_key="key-1")
    assert again == receipt.model_copy(update={"idempotent_replay": True})
    assert await world.find_by_idempotency_key(A, "key-1") == receipt
    with pytest.raises(NotFoundError):
        await world.delete(A, "Lead", "L2")


async def test_a_conditional_delete_is_refused_when_the_record_has_moved_on(world: SimulatedCrm) -> None:
    await world.human_edit("tenant-a", "Lead", "L2", {"Rating": "hot"})

    with pytest.raises(VersionConflictError, match="Lead/L2 is at version 2, not 1"):
        await world.delete(A, "Lead", "L2", expected_version="1")

    assert await world.get("tenant-a", "Lead", "L2") is not None
    await world.inject("dropped_request", operation="delete")
    with pytest.raises(TimeoutError, match="never arrived"):
        await world.delete(A, "Lead", "L2")
    assert await world.get("tenant-a", "Lead", "L2") is not None
    await world.inject("lost_response", operation="delete")
    with pytest.raises(TimeoutError, match="after the record was deleted"):
        await world.delete(A, "Lead", "L2")
    assert await world.get("tenant-a", "Lead", "L2") is None


async def test_a_record_is_created_with_a_given_or_a_generated_id(world: SimulatedCrm) -> None:
    task = {"Subject": "Call Acme", "OwnerId": "u1", "WhoId": "L1", "Status": "open"}

    named = await world.create(A, "Task", task, record_id="T1")
    generated = await world.create(A, "Task", task)

    assert (named.id, named.version, named.created, named.changed_fields) == (
        "T1",
        "1",
        True,
        ["OwnerId", "Status", "Subject", "WhoId"],
    )
    assert generated.id.startswith("task_") and generated.id != named.id
    assert (await world.read(A, "Task", "T1")).fields == task
    with pytest.raises(PermanentError, match="a Task with id 'T1' already exists"):
        await world.create(A, "Task", task, record_id="T1")
    with pytest.raises(PermanentError, match="missing required fields on Task: Subject"):
        await world.create(A, "Task", {"OwnerId": "u1"})
    with pytest.raises(PermanentError, match="'urgent' is not a valid value"):
        await world.create(A, "Task", {**task, "Priority": "urgent"})
    lead = await world.create(A, "Lead", {"Company": "Hooli"}, record_id="L9")  # read-only fields can be set
    assert lead.created and (await world.read(A, "Lead", "L9")).get("Company") == "Hooli"
    assert [w.operation for w in await world.writes("tenant-a", "Task")] == ["create", "create"]
    assert [w.version_before for w in await world.writes("tenant-a", "Task")] == [None, None]


async def test_a_create_with_a_repeated_key_returns_the_first_record(world: SimulatedCrm) -> None:
    task = {"Subject": "Call Acme", "OwnerId": "u1", "WhoId": "L1"}

    first = await world.create(A, "Task", task, idempotency_key="key-1")
    again = await world.create(A, "Task", task, idempotency_key="key-1")
    both = await asyncio.gather(*(world.create(A, "Task", task, idempotency_key="key-2") for _ in range(3)))

    assert again.id == first.id and again.idempotent_replay and not first.idempotent_replay
    assert len({receipt.id for receipt in both}) == 1
    assert len(await world.query(A, "Task", {})) == 2
    assert await world.write_count("tenant-a", "Task") == 2


# -- capabilities --------------------------------------------------------------------------------------------


async def test_a_target_without_conditional_writes_takes_any_write(
    db: Database, world: SimulatedCrm, fake_clock: FakeClock
) -> None:
    plain = await other_crm(db, fake_clock, capabilities=ConnectorCapabilities(version_kind="counter"))
    await plain.human_edit("tenant-a", "Lead", "L1", {"Rating": "warm"})

    receipt = await plain.update(A, "Lead", "L1", {"Rating": "hot"}, expected_version="1")

    assert receipt.version == "3" and (await plain.read(A, "Lead", "L1")).get("Rating") == "hot"


async def test_a_target_without_idempotency_keys_applies_a_repeat_again(
    db: Database, world: SimulatedCrm, fake_clock: FakeClock
) -> None:
    plain = await other_crm(db, fake_clock, capabilities=ConnectorCapabilities(version_kind="counter"))

    first = await plain.update(A, "Lead", "L1", {"Rating": "hot"}, idempotency_key="key-1")
    again = await plain.update(A, "Lead", "L1", {"Rating": "hot"}, idempotency_key="key-1")

    assert (first.version, again.version, again.idempotent_replay) == ("2", "3", False)
    assert await plain.write_count("tenant-a", "Lead", "L1") == 2
    assert [w.idempotency_key for w in await plain.writes("tenant-a")] == [None, None]
    assert await plain.find_by_idempotency_key(A, "key-1") is None


async def test_a_target_may_keep_keys_without_letting_you_look_them_up(
    db: Database, world: SimulatedCrm, fake_clock: FakeClock
) -> None:
    capabilities = ConnectorCapabilities(
        conditional_writes=True, idempotency_keys=True, version_kind="counter"
    )
    crm = await other_crm(db, fake_clock, capabilities=capabilities)

    await crm.update(A, "Lead", "L1", {"Rating": "hot"}, idempotency_key="key-1")

    assert await crm.find_by_idempotency_key(A, "key-1") is None
    assert (await crm.update(A, "Lead", "L1", {"Rating": "hot"}, idempotency_key="key-1")).idempotent_replay


async def test_an_etag_version_follows_the_content(
    db: Database, world: SimulatedCrm, fake_clock: FakeClock
) -> None:
    capabilities = ConnectorCapabilities(conditional_writes=True, version_kind="etag")
    crm = await other_crm(db, fake_clock, capabilities=capabilities)
    before = (await crm.read(A, "Lead", "L1")).version

    changed = await crm.update(A, "Lead", "L1", {"Rating": "hot"}, expected_version=before)
    back = await crm.update(A, "Lead", "L1", {"Rating": "cold"}, expected_version=changed.version)

    assert len(before) == 16 and changed.version != before
    assert back.version == before  # the same content has the same tag
    assert (await crm.read(A, "Lead", "L1", fields=["Company"])).version == before  # whatever fields are read
    with pytest.raises(VersionConflictError):
        await crm.update(A, "Lead", "L1", {"Rating": "warm"}, expected_version=changed.version)


async def test_a_coarse_timestamp_version_cannot_tell_two_quick_edits_apart(
    db: Database, world: SimulatedCrm, fake_clock: FakeClock
) -> None:
    capabilities = ConnectorCapabilities(
        conditional_writes=True, version_kind="timestamp", version_resolution_seconds=1.0
    )
    crm = await other_crm(db, fake_clock, capabilities=capabilities)
    fake_clock.advance(10.2)
    seen = (await crm.human_edit("tenant-a", "Lead", "L1", {"Rating": "warm"})).version

    fake_clock.advance(0.3)
    await crm.human_edit("tenant-a", "Lead", "L1", {"Rating": "hot"})  # within the same second
    slipped_through = await crm.update(A, "Lead", "L1", {"Score": 50}, expected_version=seen)
    fake_clock.advance(1.0)
    await crm.human_edit("tenant-a", "Lead", "L1", {"Rating": "cold"})

    assert slipped_through.version == seen == f"{fake_clock.now() - 1.5:.6f}"
    with pytest.raises(VersionConflictError):
        await crm.update(A, "Lead", "L1", {"Score": 60}, expected_version=seen)


async def test_a_target_with_no_versions_has_an_empty_token(
    db: Database, world: SimulatedCrm, fake_clock: FakeClock
) -> None:
    crm = await other_crm(db, fake_clock, capabilities=ConnectorCapabilities())

    assert (await crm.read(A, "Lead", "L1")).version == ""
    assert (await crm.update(A, "Lead", "L1", {"Rating": "hot"})).version == ""


# -- faults --------------------------------------------------------------------------------------------------


async def test_a_fault_fires_the_number_of_times_asked_and_no_more(world: SimulatedCrm) -> None:
    await world.inject("transient_error", times=2)
    assert [(f.kind, f.remaining, f.tenant_id, f.operation) for f in await world.faults()] == [
        ("transient_error", 2, "*", "*")
    ]

    with pytest.raises(TransientError, match="simulated 503"):
        await world.read(A, "Lead", "L1")
    with pytest.raises(TransientError):
        await world.update(A, "Lead", "L1", {"Rating": "hot"})

    assert await world.faults() == []
    assert (await world.update(A, "Lead", "L1", {"Rating": "hot"})).version == "2"
    assert await world.write_count() == 1


async def test_a_fault_can_be_aimed_at_a_tenant_an_object_a_record_or_an_operation(
    world: SimulatedCrm,
) -> None:
    await world.inject("permanent_error", tenant_id="tenant-b", message="not for you")
    await world.inject("transient_error", object_type="User")
    await world.inject("rate_limit", record_id="L2", retry_after=7)
    await world.inject("transient_error", operation="create")

    await world.read(A, "Lead", "L1")
    await world.query(A, "Lead", {})
    await world.update(A, "Lead", "L1", {"Rating": "hot"})
    assert len(await world.faults()) == 4  # nothing above matched any of them

    with pytest.raises(PermanentError, match="simulated 400, not for you"):
        await world.read(B, "Lead", "L1")
    with pytest.raises(TransientError):
        await world.query(A, "User", {})
    with pytest.raises(RateLimitedError, match="simulated 429") as limited:
        await world.read(A, "Lead", "L2")
    assert (limited.value.retry_after, limited.value.resource) == (7.0, "crm")
    with pytest.raises(TransientError):
        await world.create(A, "Task", {"Subject": "x"})
    assert await world.faults() == []


async def test_faults_fire_oldest_first_and_can_be_cleared(world: SimulatedCrm) -> None:
    await world.inject("rate_limit")
    await world.inject("transient_error", times=5)

    with pytest.raises(RateLimitedError) as limited:
        await world.read(A, "Lead", "L1")
    assert limited.value.retry_after == 5.0
    with pytest.raises(TransientError):
        await world.read(A, "Lead", "L1")
    assert [fault.remaining for fault in await world.faults()] == [4]

    await world.clear_faults()

    assert await world.faults() == []
    await world.read(A, "Lead", "L1")
    with pytest.raises(ConfigurationError, match="unknown fault kind 'gremlins'"):
        await world.inject("gremlins")  # type: ignore[arg-type]


async def test_a_faked_version_conflict_refuses_one_write(world: SimulatedCrm) -> None:
    await world.inject("version_conflict")

    with pytest.raises(VersionConflictError, match="simulated version conflict"):
        await world.update(A, "Lead", "L1", {"Rating": "hot"})

    assert await world.faults() == [] and await world.write_count() == 0
    assert (await world.update(A, "Lead", "L1", {"Rating": "hot"})).version == "2"


async def test_write_faults_wait_for_a_write_and_read_faults_for_a_read(world: SimulatedCrm) -> None:
    await world.inject("dropped_request")
    await world.inject("stale_read")
    await world.human_edit("tenant-a", "Lead", "L1", {"Rating": "warm"})

    stale = await world.read(A, "Lead", "L1")  # takes the stale read, not the dropped request
    fresh = await world.read(A, "Lead", "L1")
    assert (stale.version, stale.get("Rating")) == ("1", "cold")
    assert (fresh.version, fresh.get("Rating")) == ("2", "warm")
    assert [fault.kind for fault in await world.faults()] == ["dropped_request"]

    with pytest.raises(TimeoutError, match="the request never arrived"):
        await world.update(A, "Lead", "L1", {"Rating": "hot"})
    assert (await world.read(A, "Lead", "L1")).get("Rating") == "warm" and await world.write_count() == 0


async def test_a_stale_query_answers_from_the_previous_versions(world: SimulatedCrm) -> None:
    await world.human_edit("tenant-a", "Lead", "L2", {"Region": "apac"})
    await world.inject("stale_read")

    stale = await world.query(A, "Lead", {"Region": "amer"})
    fresh = await world.query(A, "Lead", {"Region": "amer"})

    assert [(record.id, record.version) for record in stale] == [("L2", "1"), ("L3", "1")]
    assert [record.id for record in fresh] == ["L3"]


async def test_a_lost_response_applies_the_write_and_then_times_out(world: SimulatedCrm) -> None:
    await world.inject("lost_response", times=2)

    with pytest.raises(TimeoutError, match="the response was lost after the write was applied"):
        await world.update(A, "Lead", "L1", {"Rating": "hot"}, idempotency_key="key-1")
    with pytest.raises(TimeoutError, match="the response was lost after the record was created"):
        await world.create(A, "Task", {"Subject": "Call"}, record_id="T1", idempotency_key="key-2")

    assert (await world.read(A, "Lead", "L1")).get("Rating") == "hot"
    assert (await world.read(A, "Task", "T1")).get("Subject") == "Call"
    assert await world.write_count() == 2
    found = await world.find_by_idempotency_key(A, "key-1")
    assert found is not None and found.version == "2"
    assert (await world.update(A, "Lead", "L1", {"Rating": "hot"}, idempotency_key="key-1")).idempotent_replay


async def test_a_partial_failure_reports_success_for_fields_it_did_not_write(world: SimulatedCrm) -> None:
    await world.inject("partial_failure")
    await world.inject("partial_failure", fields=["Score"])
    changes = {"Status": "working", "Score": 80, "RoutingReason": "fit"}

    half = await world.update(A, "Lead", "L1", changes)
    chosen = await world.update(A, "Lead", "L2", changes)

    assert half.changed_fields == chosen.changed_fields == ["RoutingReason", "Score", "Status"]
    first, second = await world.read(A, "Lead", "L1"), await world.read(A, "Lead", "L2")
    assert (first.get("RoutingReason"), first.get("Score"), first.get("Status")) == ("fit", 10, "new")
    assert (second.get("RoutingReason"), second.get("Score"), second.get("Status")) == (None, 80, "new")
    assert [write.changes for write in await world.writes("tenant-a")] == [
        {"RoutingReason": "fit"},
        {"Score": 80},
    ]


async def test_latency_passes_time_and_then_answers(world: SimulatedCrm, fake_clock: FakeClock) -> None:
    await world.inject("latency", seconds=12)
    started = fake_clock.now()

    record = await world.read(A, "Lead", "L1")

    assert record.get("Company") == "Acme" and fake_clock.now() == started + 12


# -- quota ---------------------------------------------------------------------------------------------------


async def test_a_request_quota_is_counted_per_tenant_and_window(
    db: Database, world: SimulatedCrm, fake_clock: FakeClock
) -> None:
    crm = await other_crm(db, fake_clock, quota_per_window=3, quota_window_seconds=60)
    await crm.read(A, "Lead", "L1")
    fake_clock.advance(20)
    await crm.query(A, "Lead", {})
    await crm.update(A, "Lead", "L1", {"Rating": "hot"})

    with pytest.raises(RateLimitedError, match="request limit of 3 per 60s exceeded") as limited:
        await crm.read(A, "Lead", "L1")

    assert (limited.value.retry_after, limited.value.resource) == (40.0, "crm")
    await crm.read(B, "Lead", "L1")  # another tenant has its own quota
    assert (await crm.get("tenant-a", "Lead", "L1")) is not None  # helpers are not charged
    fake_clock.advance(40)
    await crm.read(A, "Lead", "L1")
    await world.read(A, "Lead", "L1")  # a system without a quota is never limited


# -- helpers for tests ---------------------------------------------------------------------------------------


async def test_seeding_and_human_edits_stay_out_of_the_api_audit_log(world: SimulatedCrm) -> None:
    replaced = await world.seed("tenant-a", "Lead", "L1", {"Company": "Acme Corp", "Rating": "sizzling"})
    edited = await world.human_edit(
        "tenant-a", "Lead", "L1", {"Company": "Acme Inc", "Shoe": 44}, actor="sam"
    )

    assert (replaced.version, replaced.fields) == ("2", {"Company": "Acme Corp", "Rating": "sizzling"})
    assert (edited.version, edited.get("Company"), edited.get("Shoe")) == ("3", "Acme Inc", 44)
    assert await world.writes() == [] and await world.write_count() == 0
    (by_hand,) = await world.writes(api_only=False)
    assert (by_hand.actor, by_hand.changes, by_hand.version_before, by_hand.version_after) == (
        "sam",
        {"Company": "Acme Inc", "Shoe": 44},
        2,
        3,
    )
    assert await world.get("tenant-a", "Lead", "L404") is None
    with pytest.raises(NotFoundError):
        await world.human_edit("tenant-a", "Lead", "L404", {"Rating": "hot"})
    with pytest.raises(ConfigurationError, match="unknown object type 'Opportunity'"):
        await world.seed("tenant-a", "Opportunity", "O1", {})


async def test_the_audit_log_can_be_narrowed(world: SimulatedCrm) -> None:
    await world.update(A, "Lead", "L1", {"Rating": "hot"}, idempotency_key="key-1")
    await world.update(A, "Lead", "L1", {"Rating": "hot"}, idempotency_key="key-1")
    await world.update(A, "Lead", "L2", {"Rating": "hot"})
    await world.update(A, "User", "u1", {"OpenLeads": 3})
    await world.update(B, "Lead", "L1", {"Rating": "hot"})

    assert await world.write_count() == 4
    assert await world.write_count("tenant-a") == 3
    assert await world.write_count("tenant-a", "Lead") == 2
    assert await world.write_count("tenant-a", "Lead", "L1") == 1
    assert await world.write_count(object_type="Lead") == 3
    assert len(await world.writes("tenant-a", "Lead", "L1", include_replays=True)) == 2
    assert [write.id for write in await world.writes()] == sorted(write.id for write in await world.writes())
