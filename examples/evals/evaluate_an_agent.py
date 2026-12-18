"""Evaluate an agent: run it on a suite of cases, many times each, and put a gate on the result.

The agent sorts support tickets, as in ``examples/quickstart/agent_with_tools.py``. Its
model is scripted to stand in for a real one: it looks the order up when the ticket names
one, and it gets the category wrong now and then. A real model also gets things wrong
now and then, which is why every case is attempted several times.

Every attempt runs the workflow from an empty database of its own. The randomness is
seeded per attempt, so the script prints the same numbers every time.

Run it from the repository root::

    uv run python examples/evals/evaluate_an_agent.py
"""

from __future__ import annotations

import asyncio
import json
import random
import re
from typing import Any, Literal

from pydantic import BaseModel

from honeyguide.core import END, START, Agent, Budget, Graph, ModelRequest, ModelResponse, tool
from honeyguide.core.testing import ScriptedModel, tool_call
from honeyguide.evals import EvalCase, EvalEnv, GatePolicy, Suite, WorkflowTarget, gate, run_suite
from honeyguide.evals.checks import max_model_calls, output, status, tool_called, tool_not_called
from honeyguide.runtime import Runtime


# The agent under test.
class TicketState(BaseModel):
    ticket: str
    triage: dict[str, Any] | None = None


class Triage(BaseModel):
    category: Literal["billing", "bug", "question"]
    priority: Literal["low", "normal", "urgent"]
    reply: str


@tool
async def order_status(order_id: str) -> dict[str, Any]:
    """Look up the status of an order."""
    return {"order_id": order_id, "status": "charged twice", "amount": 42.5}


triager = Agent(
    "triage",
    instructions="You triage support tickets. Look up the order when the ticket names one.",
    tools=[order_status],
    output_type=Triage,
    output_key="triage",
    budget=Budget(max_iterations=4),
)


def build_graph() -> Graph[TicketState]:
    graph = Graph("support", TicketState)
    graph.add_node(triager)
    graph.add_edge(START, "triage")
    graph.add_edge("triage", END)
    return graph


def stand_in_model(rng: random.Random, slip: float) -> ScriptedModel:
    """A model that answers from the ticket's words, and is wrong with the probability ``slip``."""

    def answer(request: ModelRequest) -> ModelResponse:
        ticket = request.messages[1].text()
        looked_up = any(message.role == "tool" for message in request.messages)
        order = re.search(r"\b[A-Z]-\d+\b", ticket)
        if order and not looked_up:
            return ModelResponse(tool_calls=[tool_call("order_status", {"order_id": order.group()})])
        if "charged" in ticket:
            category = "billing"
        elif "crash" in ticket or "error" in ticket:
            category = "bug"
        else:
            category = "question"
        if rng.random() < slip:
            category = "question" if category != "question" else "billing"
        triage = {"category": category, "priority": "normal", "reply": "Thank you for writing in."}
        return ModelResponse(content=json.dumps(triage), parsed=triage)

    return ScriptedModel(answer, cost_per_call_usd=0.002)


# --8<-- [start:target]
def target_for(slip: float) -> WorkflowTarget:
    """The workflow as an eval target. ``build`` sets the application up for one attempt."""

    async def build(case: EvalCase, env: EvalEnv) -> Runtime:
        model = stand_in_model(env.random(), slip)  # a real application passes its router here
        runtime = Runtime(await env.database(), model=model, clock=env.clock)
        await runtime.migrate()
        runtime.register(build_graph())
        return runtime

    return WorkflowTarget("support", build)


# --8<-- [end:target]

# --8<-- [start:suite]
suite = Suite(
    "ticket-triage",
    runs=10,  # every case is attempted ten times
    checks=[status("completed"), max_model_calls(3)],  # for every case
    cases=[
        EvalCase(
            id="double-charge",
            input={"ticket": "I was charged twice for order A-100."},
            expect=[output("triage.category", equals="billing"), tool_called("order_status")],
        ),
        EvalCase(
            id="crash",
            input={"ticket": "The app crashes when I open the reports page."},
            expect=[output("triage.category", equals="bug"), tool_not_called("order_status")],
        ),
        EvalCase(
            id="shipping",
            input={"ticket": "Do you ship to Canada?"},
            expect=[output("triage.category", equals="question")],
        ),
    ],
)
# --8<-- [end:suite]


async def main() -> None:
    # --8<-- [start:run]
    result = await run_suite(suite, target_for(slip=0.1))
    print(result.summary())

    decision = gate(result, policy=GatePolicy(min_pass_rate=0.8))
    print("\ngate, at least 80% overall:", "passed" if decision.passed else "refused")
    # --8<-- [end:run]

    # --8<-- [start:failures]
    for case in result.cases:
        for attempt in case.attempts:
            for score in attempt.failed_checks():
                print(f"{case.case_id}, attempt {attempt.attempt}: {score.reason}")
    # --8<-- [end:failures]

    print()
    # --8<-- [start:worse]
    worse = await run_suite(suite, target_for(slip=0.4))
    decision = gate(worse, policy=GatePolicy(min_pass_rate=0.8))
    print(f"a worse model: {worse.passes} of {worse.runs} attempts passed")
    print("gate, at least 80% overall:", "passed" if decision.passed else "refused")
    for reason in decision.reasons:
        print(f"  {reason}")
    # --8<-- [end:worse]


if __name__ == "__main__":
    asyncio.run(main())
