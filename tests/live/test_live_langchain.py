"""A LangChain agent with a live Claude model, and a pretend payment tool behind SafeActions.

The drop-in's own tests give the agent a model that follows a script. Here Claude decides,
through LangChain's own client. So these tests see what a script cannot show: that the API
takes the governed tool as LangChain sends it, that the model asks for the call, that it
understands the answer that a call waits for a person, and that it goes on once a person
decided. They run when the key is set::

    HONEYGUIDE_LIVE_TESTS=1 ANTHROPIC_API_KEY=... uv run pytest -m live tests/live/test_live_langchain.py -v

The model is ``HONEYGUIDE_LIVE_ANTHROPIC_MODEL``, as in ``test_live_models.py``. The payment
tool writes into a list, so nothing is paid but the model's answers.

A model words its answers differently from run to run, and may look things up in another
order, so both are checked loosely. The refunds are checked exactly: none before a person
approved it, and one after.
"""

from __future__ import annotations

import os
from collections.abc import AsyncIterator, Iterator
from pathlib import Path
from typing import Any

import pytest

pytest.importorskip("langchain_anthropic")

from anthropic import DefaultAsyncHttpxClient
from langchain.agents import create_agent
from langchain_anthropic import ChatAnthropic
from langchain_core.messages import AIMessage, AnyMessage, ToolMessage
from langchain_core.runnables import RunnableConfig
from langchain_core.tools import tool
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.types import Command

from honeyguide.actions import SafeActions

LIVE = os.environ.get("HONEYGUIDE_LIVE_TESTS") == "1"

pytestmark = [
    pytest.mark.live,
    pytest.mark.skipif(not LIVE, reason="live model tests run only with HONEYGUIDE_LIVE_TESTS=1"),
    pytest.mark.skipif(not os.environ.get("ANTHROPIC_API_KEY"), reason="ANTHROPIC_API_KEY is not set"),
]

MODEL = os.environ.get("HONEYGUIDE_LIVE_ANTHROPIC_MODEL") or "claude-opus-5-5"
INSTRUCTIONS = (
    "You handle refunds for a shop. Look an order up with find_order, then refund what the customer asks "
    "for with refund_order. Do not ask the customer anything back. Tell the customer in one or two "
    "sentences what happened."
)
TICKET: RunnableConfig = {"configurable": {"thread_id": "ticket-1"}}
ONE_CHARGE = "call refund_order (amount_cents=4250, order_id='A-100')"

refunds: list[tuple[str, int]] = []
"""Stands in for the payments API: every refund that was made."""


@tool
def find_order(order_id: str) -> dict[str, Any]:
    """Look up an order: the amount of one charge, in cents, and how often it was charged."""
    return {"order_id": order_id, "amount_cents": 4250, "times_charged": 2}


@tool
def refund_order(order_id: str, amount_cents: int) -> dict[str, Any]:
    """Refund part of an order to the customer's card."""
    refunds.append((order_id, amount_cents))
    return {"refund_id": f"R-{len(refunds)}", "order_id": order_id, "amount_cents": amount_cents}


@pytest.fixture(autouse=True)
def _no_refunds() -> None:
    refunds.clear()


@pytest.fixture
def safe(tmp_path: Path) -> Iterator[SafeActions]:
    with SafeActions(f"sqlite:///{tmp_path / 'ledger.db'}", sweep_interval=None) as safe:
        yield safe


@pytest.fixture
async def http() -> AsyncIterator[DefaultAsyncHttpxClient]:
    """Connections that end with the test. LangChain does not close those that it opens itself."""
    async with DefaultAsyncHttpxClient() as client:
        yield client


def support_agent(safe: SafeActions, *, interrupt: bool, **options: Any) -> Any:
    return create_agent(
        # Low effort keeps the bill small. What the model thinks counts against max_tokens too.
        ChatAnthropic(model=MODEL, effort="low", max_tokens=4000, timeout=60, **options),
        tools=[find_order, safe.tool(refund_order, interrupt=interrupt)],
        system_prompt=INSTRUCTIONS,
        checkpointer=InMemorySaver(),
    )


def customer(text: str) -> dict[str, Any]:
    return {"messages": [{"role": "user", "content": text}]}


def said(state: dict[str, Any], *, after: int = 0) -> list[AnyMessage]:
    """The messages of the conversation, printed too: pytest shows them when a test fails."""
    messages: list[AnyMessage] = state["messages"][after:]
    for message in messages:
        calls = message.tool_calls if isinstance(message, AIMessage) else []
        print(f"{message.type}:", message.text, *(f"{call['name']}({call['args']})" for call in calls))
    return messages


def told(messages: list[AnyMessage]) -> str:
    """What the model told the customer at the end of its turn, in lower case."""
    last = messages[-1]
    assert isinstance(last, AIMessage), last
    assert last.response_metadata["stop_reason"] == "end_turn", last
    assert last.text.strip(), last
    return str(last.text).lower()


def answers(messages: list[AnyMessage]) -> list[str]:
    """What the refund tool answered the model."""
    return [str(m.content) for m in messages if isinstance(m, ToolMessage) and m.name == "refund_order"]


def test_a_refund_waits_for_a_person_and_is_made_once(safe: SafeActions) -> None:
    agent = support_agent(safe, interrupt=False)
    asked = said(agent.invoke(customer("Order A-100 was charged twice. Please refund one charge."), TICKET))
    assert refunds == []
    [request] = safe.pending()
    assert request.summary == ONE_CHARGE
    # The model understood what the tool answered: the refund waits, and was not made.
    assert any(word in told(asked) for word in ("approv", "wait", "pending", "review"))

    safe.approve(request.approval_id, by="dana")
    assert refunds == [("A-100", 4250)]
    state = agent.invoke(customer("The refund is approved now. Please make it."), TICKET)
    done = said(state, after=len(asked))
    assert "refund" in told(done)
    # A model that asks for the refund again hears of the one that was made.
    assert all('"refund_id": "R-1"' in answer for answer in answers(done))
    assert refunds == [("A-100", 4250)]
    assert safe.pending() == []


async def test_the_graph_pauses_until_a_person_decides(
    safe: SafeActions, http: DefaultAsyncHttpxClient
) -> None:
    agent = support_agent(safe, interrupt=True, http_async_client=http)
    state = await agent.ainvoke(customer("Order A-100 was charged twice. Please refund one charge."), TICKET)
    asked = said(state)
    [pause] = state["__interrupt__"]
    assert pause.value["change"] == ONE_CHARGE
    assert refunds == []

    await safe.aapprove(pause.value["approval_id"], by="dana")
    state = await agent.ainvoke(Command(resume=True), TICKET)
    done = said(state, after=len(asked))
    assert "refund" in told(done)
    assert answers(done) == ['{"refund_id": "R-1", "order_id": "A-100", "amount_cents": 4250}']
    assert refunds == [("A-100", 4250)]


def test_one_refund_is_approved_and_another_is_rejected(safe: SafeActions) -> None:
    agent = support_agent(safe, interrupt=True)
    both = "Orders A-100 and B-7 were both charged twice. Please refund one charge of each."
    state = agent.invoke(customer(both), TICKET)
    for _ in range(5):  # the model asks for both refunds in one step, or for one after the other
        if "__interrupt__" not in state:
            break
        for request in safe.pending():
            if request.summary == ONE_CHARGE:
                safe.approve(request.approval_id, by="dana")
            else:
                safe.reject(request.approval_id, by="dana", comment="B-7 was refunded by phone")
        state = agent.invoke(Command(resume={pause.id: True for pause in state["__interrupt__"]}), TICKET)
    messages = said(state)
    assert "__interrupt__" not in state, "the graph still waits after five rounds of decisions"
    assert "refund" in told(messages)
    assert any('"refund_id": "R-1"' in answer for answer in answers(messages))
    assert any("rejected by dana: B-7 was refunded by phone" in answer for answer in answers(messages))
    assert refunds == [("A-100", 4250)]
