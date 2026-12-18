"""The first agent, on Claude.

Needs the ``anthropic`` extra and a key the SDK can find, in ``ANTHROPIC_API_KEY`` for
example::

    export ANTHROPIC_API_KEY=...
    uv run python examples/providers/first_agent_claude.py
"""

from typing import Any, Literal

from pydantic import BaseModel

from honeyguide.core import Agent

model = "anthropic:claude-opus-5-5"  # the SDK reads the key from ANTHROPIC_API_KEY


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

result = triager.run_sync("I was charged twice for order A-100.", model=model)
print(result.status.value)
print(result.output if result.output is not None else result.reason)
