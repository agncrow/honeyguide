"""Two agents and a typed handoff between them.

The first agent qualifies a lead and hands it to the second, which picks an owner. The
handoff is a typed message that the runtime validates. It cannot carry the tenant or the
user the run acts for: the runtime attaches both itself.

The model is scripted, as in ``agent_with_tools.py``.

Run it from the repository root::

    uv run python examples/quickstart/two_agents.py
"""

from __future__ import annotations

import asyncio
from typing import Any, ClassVar, Literal

from pydantic import BaseModel

from honeyguide.core import (
    END,
    START,
    Agent,
    Graph,
    Handoff,
    HandoffTarget,
    ModelResponse,
    Prompt,
    Scope,
    tool,
)
from honeyguide.core.testing import ScriptedModel, tool_call
from honeyguide.runtime import Runtime


class LeadState(BaseModel):
    lead_id: str
    company: str
    assignment: dict[str, Any] | None = None


# --8<-- [start:agents]
class QualifiedLead(Handoff):
    """What the qualifier passes to the assigner."""

    schema_version: ClassVar[str] = "1"
    lead_id: str
    segment: Literal["smb", "enterprise"]
    country: str


class Assignment(BaseModel):
    owner: str
    reason: str


@tool
async def company_profile(company: str) -> dict[str, Any]:
    """Look up public facts about a company."""
    return {"company": company, "employees": 5200, "country": "DE"}


qualifier = Agent(
    "qualifier",
    instructions=Prompt(
        name="qualifier",
        version="1",
        text="Qualify the lead. Look up the company, then hand the lead to the assigner.",
    ),
    tools=[company_profile],
    handoffs=[HandoffTarget("assigner", QualifiedLead, description="Assigns a qualified lead to a rep.")],
)

assigner = Agent(
    "assigner",
    instructions="Pick the owner for the lead you are handed. Enterprise leads in DE go to rep-dach.",
    accepts=QualifiedLead,
    output_type=Assignment,
    output_key="assignment",
)


def build_graph() -> Graph[LeadState]:
    graph = Graph("lead_routing", LeadState)
    graph.add_node(qualifier)
    graph.add_node(assigner)
    graph.add_edge(START, "qualifier")
    # No edge from the qualifier: it reaches the assigner through its handoff.
    graph.add_edge("assigner", END)
    return graph


# --8<-- [end:agents]


def scripted_model() -> ScriptedModel:
    return ScriptedModel(
        [
            # The qualifier looks the company up, then hands the lead over.
            ModelResponse(tool_calls=[tool_call("company_profile", {"company": "Acme GmbH"})]),
            ModelResponse(
                tool_calls=[
                    tool_call(
                        "handoff_to_assigner",
                        {"lead_id": "L-1", "segment": "enterprise", "country": "DE"},
                    )
                ]
            ),
            # The assigner answers in the required shape.
            {"owner": "rep-dach", "reason": "Enterprise lead in Germany."},
        ]
    )


async def main(database_url: str = "sqlite://") -> None:
    runtime = await Runtime.open(database_url, model=scripted_model())
    await runtime.migrate()
    runtime.register(build_graph())

    record = await runtime.run(
        "lead_routing", {"lead_id": "L-1", "company": "Acme GmbH"}, scope=Scope.system("acme")
    )
    print(f"status: {record.status.value}")
    print(f"assignment: {(record.result or {}).get('assignment')}")

    trace = await runtime.trace(record.run_id)
    print(f"nodes: {' -> '.join(trace.node_path())}")
    for handoff in trace.handoffs():
        payload = {key: value for key, value in handoff["payload"].items() if value not in ("", [])}
        print(f"handoff: {handoff['source']} -> {handoff['target']} {payload}")
    print("trajectory:")
    for label in trace.trajectory():
        print(f"  {label}")

    await runtime.close()


if __name__ == "__main__":
    asyncio.run(main())
