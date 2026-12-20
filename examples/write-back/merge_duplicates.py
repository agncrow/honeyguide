"""Delete a record, and merge two duplicate leads in one action.

A delete goes through the action plane like any other write: the preview lists the values
that will be gone, the default policy asks a person, and the approval is bound to that
version of the record. ``Write.several`` makes several writes one action: policy decides on
all of them together, one approval covers them all, and they are made in order.

Run it from the repository root::

    uv run python examples/write-back/merge_duplicates.py
"""

from __future__ import annotations

import asyncio

from pydantic import BaseModel

from honeyguide.actions import ActionPlane, ActionRegistry, Check, SimulatedCrm, Write, default_policy
from honeyguide.core import ActionResult, Principal, Scope
from honeyguide.core.db import connect

SERVICE = Scope(tenant_id="acme", principal=Principal(id="dedupe-service", kind="service"))
DANA = Scope(tenant_id="acme", principal=Principal(id="dana", roles=("sales-ops",)))

actions = ActionRegistry()


class DeleteLead(BaseModel):
    lead_id: str


class MergeLeads(BaseModel):
    keep: str
    drop: str
    task_id: str


# --8<-- [start:delete]
@actions.action("lead.delete", connector="crm", object_type="Lead", risk="medium")
def delete_lead(p: DeleteLead) -> Write:
    """Delete a lead that was entered by mistake."""
    return Write.delete(p.lead_id)


# --8<-- [end:delete]


# --8<-- [start:merge]
@actions.action("lead.merge", connector="crm", object_type="Lead", fields=["Rating", "Task.WhoId"])
def merge_leads(p: MergeLeads) -> Write:
    """Keep one lead, move the other lead's task to it, and delete the other lead."""
    return Write.several(
        Write.update(p.keep, {"Rating": "hot"}),
        Write.update(p.task_id, {"WhoId": p.keep}, object_type="Task"),
        Write.delete(p.drop),  # last, because a delete cannot be undone
    )


@merge_leads.invariant
def same_company(check: Check[MergeLeads]) -> str | None:
    keep, _task, drop = check.records  # each record as it is now, in the order of the writes
    if keep is None or drop is None:
        return "both leads must exist"
    if keep.fields["Company"] != drop.fields["Company"]:
        return f"{keep.id} and {drop.id} are leads of different companies"
    return None


# --8<-- [end:merge]


def show(label: str, result: ActionResult) -> None:
    reasons = f" ({'; '.join(result.reasons)})" if result.reasons else ""
    print(f"{label}: {result.status.value}{reasons}")


async def approve(plane: ActionPlane, result: ActionResult) -> ActionResult:
    assert result.approval_id is not None
    await plane.approvals.approve(result.approval_id, scope=DANA)
    await plane.tick()  # no run waits for these actions, so the plane's housekeeping goes on
    return (await plane.get(result.action_id)).result()


async def main() -> None:
    db = connect("sqlite://")
    await db.open()
    crm = SimulatedCrm(db)
    plane = ActionPlane(
        db, registry=actions, connectors={"crm": crm}, policy=default_policy(approvers=["role:sales-ops"])
    )
    await plane.migrate()
    await crm.migrate()
    await crm.seed_many(
        "acme",
        "Lead",
        {
            "L1": {"Company": "Globex", "Status": "working", "Rating": "warm"},
            "L2": {"Company": "Globex", "Status": "new", "Rating": "cold"},
            "L3": {"Company": "Initech", "Status": "new", "Rating": "cold"},
            "L4": {"Company": "Test Inc", "Status": "new", "Rating": "cold"},
            "L5": {"Company": "Hooli", "Status": "working", "Rating": "warm"},
            "L6": {"Company": "Hooli", "Status": "new", "Rating": "cold"},
        },
    )
    await crm.seed_many(
        "acme",
        "Task",
        {
            "T1": {"Subject": "Call Globex back", "Status": "open", "WhoId": "L2"},
            "T3": {"Subject": "Send Initech a quote", "Status": "open", "WhoId": "L3"},
            "T6": {"Subject": "Demo for Hooli", "Status": "open", "WhoId": "L6"},
        },
    )

    print("== A delete ==")
    # --8<-- [start:propose-delete]
    result = await plane.propose("lead.delete", {"lead_id": "L4"}, scope=SERVICE, idempotency_key="delete:L4")
    # --8<-- [end:propose-delete]
    show("delete L4", result)
    assert result.diff is not None
    gone = ", ".join(f"{change.field}={change.before!r}" for change in result.diff.changes)
    print(f"the approver sees: {result.diff.describe()}, gone: {gone}")
    show("after dana approved", await approve(plane, result))
    print(f"L4 is in the CRM: {await crm.get('acme', 'Lead', 'L4') is not None}")
    again = await plane.propose(
        "lead.delete", {"lead_id": "L4"}, scope=SERVICE, idempotency_key="delete:L4:b"
    )
    show("the same delete, proposed again", again)

    print("\n== Two duplicates merged in one action ==")
    # --8<-- [start:propose-merge]
    result = await plane.propose(
        "lead.merge", {"keep": "L1", "drop": "L2", "task_id": "T1"}, scope=SERVICE, idempotency_key="merge:L2"
    )
    # --8<-- [end:propose-merge]
    show("merge L2 into L1", result)
    assert result.diff is not None
    print(f"one approval for {result.diff.describe()}")
    merged = await approve(plane, result)
    show("after dana approved", merged)
    assert merged.receipt is not None
    print(f"receipts: {', '.join(f'{part.object_type}/{part.id}' for part in merged.receipt.parts)}")
    stages = [event.stage for event in await plane.history(result.action_id)]
    print(f"stages after the approval: {', '.join(stages[stages.index('approved') :])}")
    task = await crm.get("acme", "Task", "T1")
    assert task is not None
    print(
        f"T1 belongs to {task.fields['WhoId']}, L2 is in the CRM: {await crm.get('acme', 'Lead', 'L2') is not None}"
    )

    print("\n== A rule over all the writes ==")
    show(
        "merge L3 into L1",
        await plane.propose(
            "lead.merge",
            {"keep": "L1", "drop": "L3", "task_id": "T3"},
            scope=SERVICE,
            idempotency_key="merge:L3",
        ),
    )

    print("\n== A write refused halfway ==")
    await crm.inject(
        "permanent_error", operation="delete", record_id="L6", message="L6 is locked by a workflow"
    )
    result = await plane.propose(
        "lead.merge", {"keep": "L5", "drop": "L6", "task_id": "T6"}, scope=SERVICE, idempotency_key="merge:L6"
    )
    halfway = await approve(plane, result)
    show("merge L6 into L5", halfway)
    # --8<-- [start:compensate]
    undo = await plane.compensate(result.action_id, scope=DANA, reason="L6 could not be deleted.")
    # --8<-- [end:compensate]
    show("compensation", undo)
    assert undo.diff is not None
    print(f"it wrote: {undo.diff.describe()}")
    print(f"\nwrites the CRM received: {await crm.write_count('acme')}")
    await db.close()


if __name__ == "__main__":
    asyncio.run(main())
