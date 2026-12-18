"""The writes the workflow may make to the CRM, and the rules they have to keep.

Agents propose these actions. They never call the CRM. The action plane validates each
proposal against the rules below, asks policy, and writes once.
"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field

from honeyguide.actions import ActionRegistry, Check, Write

__all__ = ["AssignOwner", "SetQualification", "actions"]

Segment = Literal["smb", "mid_market", "enterprise"]
Region = Literal["amer", "emea", "apac"]
Rating = Literal["hot", "warm", "cold"]

actions = ActionRegistry()


class SetQualification(BaseModel):
    lead_id: str
    segment: Segment
    region: Region
    rating: Rating
    score: int = Field(ge=0, le=100)


@actions.action(
    "lead.set_qualification",
    connector="crm",
    object_type="Lead",
    fields=["Segment", "Region", "Rating", "Score"],
    risk="low",
)
def set_qualification(p: SetQualification) -> Write:
    """Record the segment, region, rating and score of a lead."""
    return Write.update(
        p.lead_id, {"Segment": p.segment, "Region": p.region, "Rating": p.rating, "Score": p.score}
    )


# --8<-- [start:assign]
class AssignOwner(BaseModel):
    lead_id: str
    owner_id: str
    reason: str = Field(default="", max_length=255)


@actions.action(
    "lead.assign_owner",
    connector="crm",
    object_type="Lead",
    fields=["OwnerId", "Status", "RoutingReason"],
    risk="medium",
)
def assign_owner(p: AssignOwner) -> Write:
    """Assign the lead to a sales rep and record why."""
    return Write.update(p.lead_id, {"OwnerId": p.owner_id, "Status": "working", "RoutingReason": p.reason})


@assign_owner.invariant
async def lead_has_no_owner(check: Check[AssignOwner]) -> str | None:
    if check.record is not None and check.record.get("OwnerId"):
        return "the lead already has an owner"
    return None


@assign_owner.invariant
async def owner_can_take_the_lead(check: Check[AssignOwner]) -> str | None:
    owner = await check.read("User", check.params.owner_id)
    if owner is None or not owner.get("IsActive"):
        return "the new owner must be an active user"
    if owner.get("OutOfOffice"):
        return "the new owner is out of office"
    region = check.record.get("Region") if check.record is not None else None
    if region and owner.get("Region") != region:
        return f"the new owner must cover the lead's region ({region})"
    return None


# --8<-- [end:assign]
