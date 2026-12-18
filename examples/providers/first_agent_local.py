"""The first agent, on a model server on this machine.

Any server that speaks the OpenAI chat format works. This one is Ollama, with a model
that can call tools::

    ollama pull qwen3:8b
    uv run python examples/providers/first_agent_local.py
"""

from typing import Any, Literal

from pydantic import BaseModel

from honeyguide.core import Agent
from honeyguide.routing import ModelCatalog, ModelSpec, OpenAICompatibleProvider, Router

# The base URL goes up to and including the version path. A local server needs no key.
server = OpenAICompatibleProvider("local", base_url="http://localhost:11434/v1")
catalog = ModelCatalog([ModelSpec(id="local", provider="local", api_model="qwen3:8b")])
model = Router(catalog, [server])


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
