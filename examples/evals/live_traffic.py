"""Score a sample of the runs that end in production, and see a new version do worse.

A support workflow answers questions about refunds. Version 2 of it has a bug: it cannot
find an order that a question names. No suite had such a question, so the bug reaches
production. Live evals score a quarter of the runs that end with the same checks a suite
would use, and the summary shows version 2 passing less often than version 1.

A webhook dispatcher hands each run that ends to the live evals, as it would hand it to a
webhook. Here it runs one round at a time on a fake clock; in production it runs for good
with ``await dispatcher.run()``, in a process of its own.

Run it from the repository root::

    uv run python examples/evals/live_traffic.py
"""

from __future__ import annotations

import asyncio
from typing import Any

from pydantic import BaseModel

from honeyguide.core import END, START, Context, Graph, Message, ModelRequest, ModelResponse, Scope
from honeyguide.core.clock import FakeClock
from honeyguide.core.testing import ScriptedModel
from honeyguide.evals import LiveEvals, checks, live_summary
from honeyguide.runtime import Runtime
from honeyguide.server import WebhookDispatcher

QUESTIONS = [
    "Where is my refund?",
    "When will my refund arrive? You can reach me at ana@example.com.",
    "Can I get a refund for order A-7?",
]


class Ticket(BaseModel):
    question: str
    reply: str = ""


def support_model(request: ModelRequest) -> ModelResponse:
    """The scripted model: version 2's prompt makes it look for orders it cannot find."""
    question = request.messages[-1].content
    if request.metadata.get("version") == "2" and "order" in question:
        return ModelResponse(content="I cannot find that order.")
    return ModelResponse(content="Your refund left our bank on Monday.")


def support(version: str) -> Graph[Ticket]:
    async def answer(ctx: Context, ticket: Ticket) -> dict[str, Any]:
        request = ModelRequest(messages=[Message.user(ticket.question)], metadata={"version": version})
        return {"reply": (await ctx.model(request)).content}

    graph = Graph("support", Ticket, version=version)
    graph.add_node("answer", answer)
    graph.add_edge(START, "answer")
    graph.add_edge("answer", END)
    return graph


# --8<-- [start:live]
live = LiveEvals(
    "support-quality",
    workflows=["support"],
    checks=[checks.status("completed"), checks.output(path="reply", contains="refund")],
    sample=0.25,
)
# --8<-- [end:live]


async def main() -> None:
    clock = FakeClock()
    runtime = await Runtime.open("sqlite://", model=ScriptedModel(support_model), clock=clock)
    runtime.register(support("1"))
    runtime.register(support("2"), default=False)

    # --8<-- [start:dispatcher]
    await live.migrate(runtime.db)
    dispatcher = WebhookDispatcher(runtime.db, [live], clock=clock)
    await dispatcher.migrate()
    # --8<-- [end:dispatcher]
    await dispatcher.tick()  # the first round: what ended before it is not handed over

    for number in range(240):
        clock.advance(60)
        version = "1" if number < 120 else "2"
        await runtime.run(
            "support",
            {"question": QUESTIONS[number % len(QUESTIONS)]},
            scope=Scope.system("acme"),
            version=version,
            run_id=f"run-{number:04d}",
        )
    handed = 0
    while True:
        tick = await dispatcher.tick()  # one round takes up to 100 runs
        handed += tick.delivered
        if not (tick.found or tick.delivered):
            break
    print(f"{handed} runs ended and were handed to the live evals")

    # --8<-- [start:summary]
    summary = await live_summary(runtime.db, clock=clock, failures=3)
    for group in summary.groups:
        low, high = group.interval
        print(
            f"version {group.workflow_version}: {group.passed} of {group.runs} scored runs passed, "
            f"{group.pass_rate:.0%} (95% interval {low:.0%} to {high:.0%})"
        )
        for check in group.checks:
            print(f"  {check.name}: {check.passed} of {check.runs}")
        if group.failures:
            print(f"  latest failures: {', '.join(group.failures)}")
    # --8<-- [end:summary]
    await dispatcher.aclose()
    await runtime.close()


if __name__ == "__main__":
    asyncio.run(main())
