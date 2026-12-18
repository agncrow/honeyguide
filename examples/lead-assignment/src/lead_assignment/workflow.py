"""The lead-assignment workflow: two agents with a deterministic step between them.

::

    qualifier  ──(QualifiedLead)──▶  shortlist  ──▶  assigner  ──▶  wrap_up

``qualifier`` reads what a stranger typed into the web form, and what a look-up service
says about the company. It can be talked into things, so it cannot write anything. All
it can do is hand a :class:`QualifiedLead` on: a segment, a region, a rating and a score.
That handoff type is *constrained*, which means it has no field that could carry text.

``shortlist`` is plain code. It records the qualification and reads from the CRM who
could take the lead.

``assigner`` chooses among those reps by the tenant's routing rules, which it gets from
memory, and proposes the assignment. It never sees the text the qualifier read. The
action plane checks the proposal against the rules in :mod:`lead_assignment.actions`
before anything is written.
"""

from __future__ import annotations

import json
from typing import Any, ClassVar

from pydantic import BaseModel, Field

from honeyguide.core import (
    END,
    START,
    Agent,
    Budget,
    Context,
    ContextQuery,
    Graph,
    Handoff,
    HandoffTarget,
    LookupSpec,
    MemoryLayer,
    Prompt,
    TrustLevel,
    tool,
)

from .actions import Rating, Region, Segment
from .data import COMPANIES

__all__ = ["WORKFLOW", "Assignment", "LeadState", "QualifiedLead", "build_graph", "company_profile"]

WORKFLOW = "lead-assignment"
LEAD_FIELDS = ("FirstName", "LastName", "Title", "Company", "Email", "Country", "LeadSource", "Description")


class LeadState(BaseModel):
    lead_id: str
    segment: str = ""
    region: str = ""
    rating: str = ""
    score: int = 0
    account_owner: str = ""
    """The owner of the customer account the lead belongs to, when it belongs to one."""
    candidates: list[dict[str, Any]] = []
    """The reps who cover the lead's region and segment, as the CRM has them."""
    assignment: dict[str, Any] | None = None
    """What the assigner decided: ``owner_id`` and ``reason``."""
    outcome: str = ""
    """``assigned`` or ``unassigned``."""
    owner_id: str = ""
    """The owner the CRM has for the lead when the run ends."""


# --8<-- [start:handoff]
class QualifiedLead(Handoff):
    """What the qualifier passes on. No field of it can carry a sentence."""

    schema_version: ClassVar[str] = "1"
    constrained: ClassVar[bool] = True

    lead_id: str = Field(pattern=r"^[A-Za-z0-9_-]+$", max_length=40)
    segment: Segment
    region: Region
    rating: Rating
    score: int = Field(ge=0, le=100)


# --8<-- [end:handoff]


class Assignment(BaseModel):
    """The assigner's answer."""

    owner_id: str | None
    reason: str


@tool
async def company_profile(domain: str) -> dict[str, Any]:
    """Look up the size and industry of a company by its e-mail domain."""
    return {"domain": domain, **COMPANIES.get(domain.lower(), {"employees": None, "industry": None})}


# --8<-- [start:qualifier]
qualifier = Agent(
    "qualifier",
    instructions=Prompt(
        name="lead-qualifier",
        version="1",
        text=(
            "You qualify inbound sales leads. Read the lead, look its company up, and hand it on "
            "with a segment (smb below 100 employees, mid_market below 1000, enterprise above), "
            "the sales region of its country, a score from 0 to 100 and a rating "
            "(hot from 70, warm from 45, cold below)."
        ),
    ),
    tools=[company_profile],
    handoffs=[HandoffTarget("shortlist", QualifiedLead, description="Finds the reps who can take the lead.")],
    task_type="lead_qualification",
    # The lead is read live from the CRM, for the tenant of the run. Its free-text fields
    # arrive as data blocks that are labelled as written by an outsider.
    context=lambda ctx, state: ContextQuery(
        layers=(),
        lookups=(
            LookupSpec(connector="crm", object_type="Lead", record_id=state.lead_id, fields=LEAD_FIELDS),
        ),
    ),
    input=lambda state, handoff: f"Qualify the lead {state.lead_id}.",
    budget=Budget(max_iterations=4),
)
# --8<-- [end:qualifier]


# --8<-- [start:shortlist]
async def shortlist(ctx: Context, state: LeadState) -> dict[str, Any]:
    """Record the qualification and read from the CRM who could take the lead."""
    found = ctx.handoff
    assert isinstance(found, QualifiedLead)
    await ctx.propose(
        "lead.set_qualification",
        {
            "lead_id": state.lead_id,
            "segment": found.segment,
            "region": found.region,
            "rating": found.rating,
            "score": found.score,
        },
        rationale="The qualifier's findings.",
    )
    lead = await ctx.lookup("crm", "Lead", state.lead_id, fields=["AccountId"])
    account_owner = ""
    if lead.get("AccountId"):
        account = await ctx.lookup("crm", "Account", str(lead.get("AccountId")), fields=["OwnerId"])
        account_owner = str(account.get("OwnerId") or "")
    reps = await ctx.query(
        "crm",
        "User",
        {"IsActive": True, "Region": found.region, "Segment": found.segment},
        fields=["Name", "OpenLeads", "Capacity", "OutOfOffice"],
    )
    return {
        "segment": found.segment,
        "region": found.region,
        "rating": found.rating,
        "score": found.score,
        "account_owner": account_owner,
        "candidates": [
            {
                "id": rep.id,
                "name": rep.get("Name"),
                "open_leads": rep.get("OpenLeads") or 0,
                "capacity": rep.get("Capacity") or 0,
                "out_of_office": bool(rep.get("OutOfOffice")),
            }
            for rep in reps
        ],
    }


# --8<-- [end:shortlist]


def _assigner_input(state: LeadState, handoff: Handoff | None) -> str:
    facts = state.model_dump(include={"lead_id", "segment", "region", "rating", "score", "account_owner"})
    return "Assign this lead.\n" + json.dumps(
        {**facts, "candidates": state.candidates}, indent=2, sort_keys=True
    )


# --8<-- [start:assigner]
assigner = Agent(
    "assigner",
    instructions=Prompt(
        name="lead-assigner",
        version="1",
        text=(
            "You assign a qualified lead to a sales rep. Choose the owner by the routing rules in the "
            "reference material and propose the assignment. If nobody can take the lead, assign nobody "
            "and say why."
        ),
    ),
    actions=["lead.assign_owner"],  # the only write this agent can ask for
    task_type="lead_assignment",
    # Only content the tenant has reviewed: text from outside that sits in the same memory
    # is filtered out before the search runs.
    context=lambda ctx, state: ContextQuery(
        text=f"lead routing rules for {state.segment} leads in {state.region}",
        layers=(MemoryLayer.SEMANTIC,),
        min_trust=TrustLevel.TENANT_VERIFIED,
        top_k=2,
        token_budget=600,
    ),
    input=_assigner_input,
    output_type=Assignment,
    output_key="assignment",
    budget=Budget(max_iterations=5),
)
# --8<-- [end:assigner]


# --8<-- [start:graph]
async def wrap_up(ctx: Context, state: LeadState) -> dict[str, Any]:
    """Read back what the CRM holds now. The CRM is the record, not the model's answer."""
    lead = await ctx.lookup("crm", "Lead", state.lead_id, fields=["OwnerId"])
    owner = str(lead.get("OwnerId") or "")
    return {"owner_id": owner, "outcome": "assigned" if owner else "unassigned"}


def build_graph() -> Graph[LeadState]:
    graph = Graph(WORKFLOW, LeadState)
    graph.add_node(qualifier)
    graph.add_node("shortlist", shortlist, accepts=QualifiedLead)
    graph.add_node(assigner)
    graph.add_node("wrap_up", wrap_up)
    graph.add_edge(START, "qualifier")
    # No edge from the qualifier: it reaches the shortlist through its handoff.
    graph.add_edge("shortlist", "assigner")
    graph.add_edge("assigner", "wrap_up")
    graph.add_edge("wrap_up", END)
    return graph


# --8<-- [end:graph]
