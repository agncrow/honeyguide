"""The smallest agent: a tool, an answer of a fixed shape, and one call to run it.

The model in this example is scripted, so the script needs no API key and prints the same
thing every time. With a real model, name it instead of passing the scripted one:
``triager.run_sync(ticket, model="anthropic:claude-opus-5-5")``.

Run it from the repository root::

    uv run python examples/quickstart/first_agent.py
"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel

from honeyguide.core import Agent, ModelResponse
from honeyguide.core.testing import ScriptedModel, tool_call


# --8<-- [start:agent]
class Triage(BaseModel):
    category: Literal["billing", "bug", "question"]
    reply: str


def order_status(order_id: str) -> dict[str, Any]:
    """Look up the status of an order."""
    return {"order_id": order_id, "status": "charged twice", "amount": 42.5}


triager = Agent(
    "triage",
    instructions="You triage support tickets. Look up the order before you answer.",
    tools=[order_status],
    output_type=Triage,
)
# --8<-- [end:agent]


def scripted_model() -> ScriptedModel:
    """What a real model would do here: call the tool, then answer in the required shape."""
    return ScriptedModel(
        [
            ModelResponse(tool_calls=[tool_call("order_status", {"order_id": "A-100"})]),
            {
                "category": "billing",
                "reply": "We charged you twice for order A-100 and will refund one charge.",
            },
        ]
    )


def main() -> None:
    model = scripted_model()
    # --8<-- [start:run]
    result = triager.run_sync("I was charged twice for order A-100.", model=model)
    print(f"status: {result.status.value}")
    print(f"output: {result.output!r}")
    # --8<-- [end:run]

    # --8<-- [start:trace]
    print("trajectory:")
    for label in result.trace.trajectory():
        print(f"  {label}")
    usage = result.usage
    print(f"usage: {usage.model_calls} model calls, {usage.tool_calls} tool call")
    # --8<-- [end:trace]


if __name__ == "__main__":
    main()
