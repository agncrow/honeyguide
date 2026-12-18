"""The smallest agent: instructions, a model and one answer.

The model in this example is scripted, so the script needs no API key and prints the same
thing every time. ``agent_with_tools.py`` adds a tool, a typed answer and a budget.

Run it from the repository root::

    uv run python examples/quickstart/first_agent.py
"""

from __future__ import annotations

import asyncio

from pydantic import BaseModel

from honeyguide.core import Agent, Scope, sequential
from honeyguide.core.testing import ScriptedModel
from honeyguide.runtime import Runtime


# --8<-- [start:agent]
class Question(BaseModel):
    question: str
    answer: str = ""


assistant = Agent(
    "assistant",
    instructions="Answer the question in one sentence.",
    output_key="answer",  # the state field that receives the answer
)

# A graph with one node. sequential() builds a pipeline of nodes in one call.
graph = sequential("ask", Question, [assistant])
# --8<-- [end:agent]


async def main(database_url: str = "sqlite://") -> None:
    # --8<-- [start:run]
    # A scripted model stands in for a real one: it returns this answer to the first call.
    model = ScriptedModel(["A honeyguide is a bird that leads people to the nests of wild bees."])

    runtime = await Runtime.open(database_url, model=model)
    await runtime.migrate()
    runtime.register(graph)

    run = await runtime.run("ask", {"question": "What is a honeyguide?"}, scope=Scope.system("acme"))
    print(f"status: {run.status.value}")
    print(f"answer: {(run.result or {}).get('answer')}")
    # --8<-- [end:run]

    # What the model was shown: the agent's instructions, then the state as the input.
    request = model.calls[0]
    print(f"the model saw {len(request.messages)} messages: {[m.role for m in request.messages]}")

    trace = await runtime.trace(run.run_id)
    usage = trace.usage()
    print(f"usage: {usage.model_calls} model call, {usage.tool_calls} tool calls")

    await runtime.close()


if __name__ == "__main__":
    asyncio.run(main())
