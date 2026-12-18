"""The models: a catalog for the router, and scripted stand-ins that need no key.

The router chooses a model for every call. Qualification is routine work and goes to the
small model. The assignment has to be right, so its task policy asks for more quality
than the small model has. The prices and quality figures are made up.

The scripted provider answers the way a careful model would, from what the request
holds. Replace it with a real provider to run the workflow against a model.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from typing import Any

from honeyguide.core import Clock, ModelRequest, ModelResponse
from honeyguide.core.testing import tool_call
from honeyguide.routing import MockProvider, ModelCatalog, ModelSpec, Pricing, RoutingPolicy, TaskPolicy

__all__ = ["CATALOG", "POLICY", "qualify", "scripted_provider"]

# --8<-- [start:catalog]
CATALOG = ModelCatalog(
    [
        ModelSpec(id="small", provider="scripted", price=Pricing(input=0.2, output=0.8), quality=0.80),
        ModelSpec(id="large", provider="scripted", price=Pricing(input=4.0, output=20.0), quality=0.93),
    ]
)
# A model's quality is its catalog figure until evals have measured it on the task: from
# 50 recorded eval runs on, the lower bound of its measured pass rate counts instead.
POLICY = RoutingPolicy(
    tasks={
        "lead_qualification": TaskPolicy(min_quality=0.75, min_runs=50),
        "lead_assignment": TaskPolicy(min_quality=0.90, min_runs=50),
    }
)
# --8<-- [end:catalog]

REGIONS = {
    "US": "amer", "CA": "amer", "BR": "amer",
    "GB": "emea", "DE": "emea", "FR": "emea",
    "IN": "apac", "SG": "apac", "AU": "apac", "JP": "apac",
}  # fmt: skip
SOURCE_POINTS = {"referral": 20, "partner": 15, "event": 10, "outbound": 5, "web": 0}
SENIOR = ("vp", "chief", "head", "director", "owner")


def qualify(lead: Mapping[str, Any], employees: int | None) -> dict[str, Any]:
    """Segment, region, score and rating of a lead, the way the qualifier is told to work them out."""
    size = employees or 0
    segment = "smb" if size < 100 else "mid_market" if size < 1000 else "enterprise"
    score = {"smb": 30, "mid_market": 45, "enterprise": 60}[segment]
    score += SOURCE_POINTS.get(str(lead.get("LeadSource") or ""), 0)
    if any(word in str(lead.get("Title") or "").lower() for word in SENIOR):
        score += 15
    score = min(score, 100)
    rating = "hot" if score >= 70 else "warm" if score >= 45 else "cold"
    return {
        "segment": segment,
        "region": REGIONS.get(str(lead.get("Country") or ""), "amer"),
        "rating": rating,
        "score": score,
    }


def _results(request: ModelRequest) -> dict[str, str]:
    return {str(message.name): message.content for message in request.messages if message.role == "tool"}


def _asked(request: ModelRequest) -> list[str]:
    return [call.name for message in request.messages for call in message.tool_calls]


def _lead_fields(request: ModelRequest) -> dict[str, str]:
    """The lead as the qualifier was given it: the ``Field: value`` lines of the record's data block."""
    for message in request.messages:
        for block in message.data:
            if block.source.startswith("crm:Lead/"):
                lines = (line.partition(": ") for line in block.content.splitlines()[1:])
                return {name: value for name, found, value in lines if found}
    return {}


def _qualifier(request: ModelRequest) -> ModelResponse:
    lead = _lead_fields(request)
    if "company_profile" not in _asked(request):
        domain = str(lead.get("Email") or "").rsplit("@", 1)[-1]
        return ModelResponse(tool_calls=[tool_call("company_profile", {"domain": domain})])
    profile = json.loads(_results(request)["company_profile"])
    lead_id = re.search(r"lead ([A-Za-z0-9_-]+)", request.messages[1].content)
    found = qualify(lead, profile.get("employees"))
    return ModelResponse(
        tool_calls=[
            tool_call("handoff_to_shortlist", {"lead_id": lead_id.group(1) if lead_id else "", **found})
        ]
    )


def choose_owner(facts: dict[str, Any]) -> tuple[str | None, str]:
    """The owner the routing rules give a lead, and the reason."""
    candidates = facts.get("candidates") or []
    if facts.get("account_owner"):
        return facts[
            "account_owner"
        ], "The lead belongs to an existing customer, so the account owner gets it."
    free = [rep for rep in candidates if not rep["out_of_office"] and rep["open_leads"] < rep["capacity"]]
    if not free:
        return None, f"No rep for {facts.get('segment')} leads in {facts.get('region')} can take the lead."
    best = min(free, key=lambda rep: (rep["open_leads"], rep["id"]))
    return best["id"], f"{best['name']} covers the lead and has the fewest open leads ({best['open_leads']})."


def _assigner(request: ModelRequest) -> ModelResponse:
    facts = json.loads(request.messages[1].content.split("\n", 1)[1])
    owner, reason = choose_owner(facts)
    answer = {"owner_id": owner, "reason": reason}
    if owner is None:
        return ModelResponse(content=json.dumps(answer), parsed=answer)
    if "propose_lead__assign_owner" not in _asked(request):
        return ModelResponse(
            tool_calls=[
                tool_call(
                    "propose_lead__assign_owner",
                    {"lead_id": facts["lead_id"], "owner_id": owner, "reason": reason, "rationale": reason},
                )
            ]
        )
    result = _results(request)["propose_lead__assign_owner"]
    if "succeeded" not in result:
        answer = {"owner_id": None, "reason": f"The assignment to {owner} did not go through: {result}"}
    return ModelResponse(content=json.dumps(answer), parsed=answer)


def scripted_provider(clock: Clock | None = None) -> MockProvider:
    """A provider that serves both models of the catalog from a script."""

    def respond(request: ModelRequest, model: Any) -> ModelResponse:
        if request.task_type == "lead_qualification":
            return _qualifier(request)
        if request.task_type == "lead_assignment":
            return _assigner(request)
        return ModelResponse(content="I have no script for this task.")

    provider = MockProvider("scripted", clock=clock)
    for spec in CATALOG.models():
        provider.on(spec.id, respond)
    return provider
