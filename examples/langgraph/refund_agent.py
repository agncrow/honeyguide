"""A LangGraph agent whose refund tool waits for a person's approval and refunds once.

The agent is LangChain's ``create_agent``, which runs on LangGraph, with two tools: one
looks an order up and one refunds it. ``safe.tool`` puts the refund behind Honeyguide.
Policy says that a refund needs a person, so the graph pauses until someone approves the
exact call; then the refund is made, once. When the model asks for the same refund again,
it gets the refund that was made, and the payments API is not called a second time.

The model is scripted, so the example runs offline and needs no API key. Any LangChain
chat model can take its place.

Run it from the repository root::

    uv run python examples/langgraph/refund_agent.py
"""

from __future__ import annotations

import re
import uuid
from typing import Any

from langchain.agents import create_agent
from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
from langchain_core.messages import AIMessage, ToolMessage
from langchain_core.runnables import RunnableConfig
from langchain_core.tools import tool
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.types import Command

from honeyguide.actions import SafeActions

TICKET = "I was charged twice for order A-100."


class Payments:
    """Stands in for a payments API."""

    def __init__(self) -> None:
        self.refunds: list[dict[str, Any]] = []

    def refund(self, order_id: str, amount_cents: int) -> dict[str, Any]:
        made = {"refund_id": f"R-{len(self.refunds) + 1}", "order_id": order_id, "amount_cents": amount_cents}
        self.refunds.append(made)
        return made


payments = Payments()


class ScriptedModel(GenericFakeChatModel):
    """Gives the answers a real model would give, in order."""

    def bind_tools(self, tools: Any, **kwargs: Any) -> ScriptedModel:
        return self


def calls(name: str, **arguments: Any) -> AIMessage:
    return AIMessage(
        content="", tool_calls=[{"name": name, "args": arguments, "id": f"call_{uuid.uuid4().hex[:8]}"}]
    )


model = ScriptedModel(
    messages=iter(
        [
            calls("find_order", order_id="A-100"),
            calls("refund_order", order_id="A-100", amount_cents=4250),
            AIMessage(content="Sorry about that! I refunded the second charge of $42.50."),
            calls("refund_order", order_id="A-100", amount_cents=4250),
            AIMessage(content="Yes: refund R-1 of $42.50 went through."),
        ]
    )
)

# --8<-- [start:agent]
safe = SafeActions()  # the ledger, in honeyguide.db: every call, who approved it, what it answered


@tool
def find_order(order_id: str) -> dict[str, Any]:
    """Look up an order."""
    return {"order_id": order_id, "amount_cents": 4250, "times_charged": 2}


@tool
def refund_order(order_id: str, amount_cents: int) -> dict[str, Any]:
    """Refund part of an order to the customer's card."""
    return payments.refund(order_id, amount_cents)


agent = create_agent(
    model,
    tools=[find_order, safe.tool(refund_order, interrupt=True)],
    checkpointer=InMemorySaver(),
)
# --8<-- [end:agent]


def without_ids(text: str) -> str:
    """Text without the ids that differ from run to run."""
    return re.sub(r"\b(apr|act)_[0-9a-f]+", r"\1_...", text)


def show(state: dict[str, Any], seen: int) -> int:
    """Print what the model and the tools said since the last turn."""
    messages = state["messages"]
    for message in messages[seen:]:
        if isinstance(message, AIMessage):
            for call in message.tool_calls:
                arguments = ", ".join(f"{key}={value!r}" for key, value in call["args"].items())
                print(f"model: {call['name']}({arguments})")
            if message.content:
                print(f"model: {message.content}")
        elif isinstance(message, ToolMessage):
            print(f"{message.name} answers: {without_ids(str(message.content))}")
    return len(messages)


def main() -> None:
    config: RunnableConfig = {"configurable": {"thread_id": f"ticket-{uuid.uuid4().hex[:8]}"}}

    print("== The agent works on a ticket ==")
    print(f"customer: {TICKET}")
    # --8<-- [start:pause]
    state = agent.invoke({"messages": [{"role": "user", "content": TICKET}]}, config)
    question = state["__interrupt__"][0].value  # the graph paused: the refund waits for a person
    # --8<-- [end:pause]
    seen = show(state, 1)
    print(f"the graph paused: {without_ids(question['message'])}")
    print(f"dana is asked to approve: {question['change']}")
    print(f"  because: {question['reasons'][0]}")

    print("\n== Dana approves the exact call, and the graph goes on ==")
    # --8<-- [start:approve]
    safe.approve(question["approval_id"], by="dana")  # or: honeyguide approvals approve <id> --as dana
    state = agent.invoke(Command(resume=True), config)
    # --8<-- [end:approve]
    seen = show(state, seen)

    print("\n== The model asks for the same refund again ==")
    state = agent.invoke({"messages": [{"role": "user", "content": "Did the refund go through?"}]}, config)
    show(state, seen + 1)
    print(f"\nrefunds the payments API made: {len(payments.refunds)}")
    safe.close()


if __name__ == "__main__":
    main()
