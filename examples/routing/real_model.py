"""Run an agent on a real model.

Without ``--live`` the script sends nothing. It builds the router and prints which model
the agent's call would go to::

    uv run python examples/routing/real_model.py

With ``--live`` it calls the model. Which one comes from the environment:

* ``MODEL_BASE_URL`` and ``MODEL_NAME``: a server that speaks the OpenAI chat format, for
  example a model server on your own machine. ``MODEL_API_KEY`` is sent when it is set.
* otherwise ``ANTHROPIC_API_KEY``: Claude, through the official SDK.

::

    ANTHROPIC_API_KEY=... uv run python examples/routing/real_model.py --live
    MODEL_BASE_URL=http://localhost:8000/v1 MODEL_NAME=... uv run python examples/routing/real_model.py --live

A live run costs what your provider charges for one short question.
"""

from __future__ import annotations

import asyncio
import os
import sys
from collections.abc import Mapping

from pydantic import BaseModel

from honeyguide.core import END, START, Agent, EventType, Graph, Message, ModelRequest, RunStatus, Scope
from honeyguide.routing import (
    AnthropicProvider,
    ModelCatalog,
    ModelSpec,
    OpenAICompatibleProvider,
    Pricing,
    Router,
)
from honeyguide.runtime import Runtime

SCOPE = Scope.system("acme")


class Question(BaseModel):
    question: str
    answer: str = ""


assistant = Agent(
    "assistant",
    instructions="Answer the question in one sentence.",
    output_key="answer",
)


def build_graph() -> Graph[Question]:
    graph = Graph("ask", Question)
    graph.add_node(assistant)
    graph.add_edge(START, "assistant")
    graph.add_edge("assistant", END)
    return graph


# --8<-- [start:router]
def build_router(env: Mapping[str, str]) -> Router:
    """A router with one model. Which one depends on what the environment holds."""
    if env.get("MODEL_BASE_URL"):
        server = OpenAICompatibleProvider(
            "server",
            base_url=env["MODEL_BASE_URL"],  # up to and including the version path, such as /v1
            api_key=env.get("MODEL_API_KEY"),  # sent as a bearer token when it is set
        )
        local = ModelSpec(id="local", provider="server", api_model=env["MODEL_NAME"])
        return Router(ModelCatalog([local]), [server])

    if env.get("ANTHROPIC_API_KEY"):
        claude = ModelSpec(
            id="claude",
            provider="anthropic",
            api_model="claude-opus-5-5",
            context_tokens=1_000_000,
            max_output_tokens=128_000,
            forced_tool_choice=False,
            # Dollars per million tokens. Check them against the provider's price list.
            price=Pricing(input=4.0, output=20.0, cache_read=0.2, cache_write=5.0),
        )
        return Router(ModelCatalog([claude]), [AnthropicProvider(api_key=env["ANTHROPIC_API_KEY"])])

    raise SystemExit("set ANTHROPIC_API_KEY, or MODEL_BASE_URL and MODEL_NAME")


# --8<-- [end:router]


async def plan() -> None:
    """Build the router as for Claude and ask where a call would go. Nothing is sent."""
    router = build_router({"ANTHROPIC_API_KEY": "placeholder"})
    request = ModelRequest(messages=[Message.user("What is a honeyguide?")])
    planned = await router.explain(request, scope=SCOPE)
    print("plan only: nothing is sent. Add --live to call the model.")
    print(f"providers: {sorted(router.providers)}")
    print(f"models: {[f'{spec.id} = {spec.name_at_provider}' for spec in router.catalog]}")
    print(f"the agent's call would go to: {planned.candidates}")
    await router.aclose()


async def live(database_url: str = "sqlite://") -> None:
    # --8<-- [start:run]
    router = build_router(os.environ)
    runtime = await Runtime.open(database_url, model=router)  # the router is the model gateway
    await runtime.migrate()
    runtime.register(build_graph())

    run = await runtime.run("ask", {"question": "What is a honeyguide?"}, scope=SCOPE)
    trace = await runtime.trace(run.run_id)
    print(f"status: {run.status.value}")
    for event in trace.events_of(EventType.CALL_RETRY):
        print(f"attempt {event.payload['attempt']} failed: {event.payload['error']['message']}")
    if run.status is RunStatus.WAITING:
        print("the run is parked until its next attempt, and a worker would continue it")
    elif run.error:
        print(f"error: {run.error.get('type')}: {run.error.get('message')}")
    else:
        print(f"answer: {(run.result or {}).get('answer')}")

    for call in trace.model_calls():
        if isinstance(call.output, dict):
            print(f"answered by: {call.output.get('model')} at {call.output.get('provider')}")
    usage = trace.usage()
    print(f"usage: {usage.model_calls} model call, {usage.tokens} tokens, ${usage.cost_usd:.4f}")
    # --8<-- [end:run]

    await runtime.close()
    await router.aclose()


if __name__ == "__main__":
    asyncio.run(live() if "--live" in sys.argv[1:] else plan())
