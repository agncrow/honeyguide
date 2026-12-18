"""An agent with a tool, a typed answer and a budget.

The model in this example is scripted, so the script needs no API key and prints the same
thing every time. Honeyguide talks to models through one small interface, the model
gateway, and ``ScriptedModel`` is the implementation that tests use.

Run it from the repository root::

    uv run python examples/quickstart/agent_with_tools.py
"""

from __future__ import annotations

import asyncio
from typing import Any, Literal

from pydantic import BaseModel

from honeyguide.core import END, START, Agent, Budget, Graph, ModelResponse, Scope, tool
from honeyguide.core.testing import ScriptedModel, tool_call
from honeyguide.runtime import Runtime


# --8<-- [start:agent]
class TicketState(BaseModel):
    ticket: str
    triage: dict[str, Any] | None = None


class Triage(BaseModel):
    """The answer the agent must give. The runtime validates the model's output against it."""

    category: Literal["billing", "bug", "question"]
    priority: Literal["low", "normal", "urgent"]
    reply: str


@tool
async def order_status(order_id: str) -> dict[str, Any]:
    """Look up the status of an order."""
    return {"order_id": order_id, "status": "charged twice", "amount": 42.5}


triager = Agent(
    "triage",
    instructions="You triage support tickets. Look up the order before you answer.",
    tools=[order_status],
    output_type=Triage,
    output_key="triage",  # the state field that receives the answer
    budget=Budget(max_iterations=4, max_cost_usd=0.10),
)
# --8<-- [end:agent]


def build_graph() -> Graph[TicketState]:
    graph = Graph("support", TicketState)
    graph.add_node(triager)
    graph.add_edge(START, "triage")
    graph.add_edge("triage", END)
    return graph


def scripted_model() -> ScriptedModel:
    """What a real model would do here: call the tool, then answer in the required shape."""
    return ScriptedModel(
        [
            ModelResponse(tool_calls=[tool_call("order_status", {"order_id": "A-100"})]),
            {
                "category": "billing",
                "priority": "urgent",
                "reply": "We charged you twice for order A-100 and will refund one charge.",
            },
        ],
        cost_per_call_usd=0.002,
    )


async def main(database_url: str = "sqlite://") -> None:
    model = scripted_model()
    runtime = await Runtime.open(database_url, model=model)
    await runtime.migrate()
    runtime.register(build_graph())

    record = await runtime.run(
        "support",
        {"ticket": "I was charged twice for order A-100."},
        scope=Scope.system("acme"),
    )
    print(f"status: {record.status.value}")
    print(f"triage: {(record.result or {}).get('triage')}")

    trace = await runtime.trace(record.run_id)
    print("trajectory:")
    for label in trace.trajectory():
        print(f"  {label}")
    usage = trace.usage()
    print(f"usage: {usage.model_calls} model calls, {usage.tool_calls} tool call, ${usage.cost_usd:.3f}")

    await runtime.close()


if __name__ == "__main__":
    asyncio.run(main())
