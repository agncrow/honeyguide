"""LangChain tools behind SafeActions, in LangGraph and LangChain agents."""

from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path
from typing import Annotated, Any

import pytest

pytest.importorskip("langchain_core")
pytest.importorskip("langgraph")

from langchain.agents import create_agent
from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
from langchain_core.messages import AIMessage, ToolMessage
from langchain_core.runnables import RunnableConfig
from langchain_core.tools import InjectedToolArg, InjectedToolCallId, StructuredTool, ToolException, tool
from langchain_core.utils.function_calling import convert_to_openai_tool
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.types import Command

from honeyguide.actions import PlaneSettings, SafeActions
from honeyguide.actions.langchain import GovernedTool
from honeyguide.core import Principal, Scope, TrustLevel
from honeyguide.core.errors import ConfigurationError
from honeyguide.core.testing import SimulatedCrash, crash_at


class ScriptedChatModel(GenericFakeChatModel):
    """LangChain's fake chat model, which can be given tools."""

    def bind_tools(self, tools: Any, **kwargs: Any) -> ScriptedChatModel:
        return self


def scripted(*turns: AIMessage) -> ScriptedChatModel:
    return ScriptedChatModel(messages=iter(turns))


def asks(name: str, arguments: dict[str, Any], call_id: str) -> AIMessage:
    return AIMessage(content="", tool_calls=[{"name": name, "args": arguments, "id": call_id}])


@pytest.fixture
def safe(tmp_path: Path) -> Iterator[SafeActions]:
    with SafeActions(f"sqlite:///{tmp_path / 'ledger.db'}", sweep_interval=None) as safe:
        yield safe


refunds: list[dict[str, Any]] = []


@tool
def refund_order(order_id: str, amount_cents: int) -> dict[str, Any]:
    """Refund part of an order to the customer's card."""
    refund = {"refund_id": f"R-{len(refunds) + 1}", "order_id": order_id, "amount_cents": amount_cents}
    refunds.append(refund)
    return refund


@tool
def find_order(order_id: str) -> dict[str, Any]:
    """Look up an order."""
    return {"order_id": order_id, "amount_cents": 4250, "times_charged": 2}


@pytest.fixture(autouse=True)
def _no_refunds() -> None:
    refunds.clear()


def tool_messages(result: dict[str, Any]) -> list[tuple[str, str, Any]]:
    return [(m.name or "", m.status, m.content) for m in result["messages"] if isinstance(m, ToolMessage)]


def test_the_governed_tool_looks_like_the_tool_to_a_model(safe: SafeActions) -> None:
    governed = safe.tool(refund_order)
    assert isinstance(governed, GovernedTool)
    assert governed.name == "refund_order"
    assert governed.description.startswith("Refund part of an order to the customer's card.")
    assert "the same call is made once" in governed.description
    # The model sees the same arguments.
    seen = convert_to_openai_tool(governed)["function"]
    assert seen["parameters"] == convert_to_openai_tool(refund_order)["function"]["parameters"]
    assert governed.action == "tools.refund_order"
    assert governed.wrapped is refund_order


def test_a_call_waits_for_a_person_and_is_made_once(safe: SafeActions) -> None:
    governed = safe.tool(refund_order)
    call = {"type": "tool_call", "name": "refund_order", "args": {"order_id": "A-100", "amount_cents": 4250}}

    waiting = governed.invoke({**call, "id": "c1"})
    assert waiting.status == "success"  # waiting is not an error; the agent says so and goes on
    assert waiting.content.startswith("Not done yet: this call waits for a person's approval (approval apr_")
    assert refunds == []

    approval = safe.pending()[0]
    assert approval.action == "tools.refund_order"
    assert approval.summary == "call refund_order (amount_cents=4250, order_id='A-100')"
    safe.approve(approval.approval_id, by="dana")

    made = governed.invoke({**call, "id": "c2"})
    assert made.content == '{"refund_id": "R-1", "order_id": "A-100", "amount_cents": 4250}'
    # Called directly, it answers what the tool's message said.
    again = governed.invoke({"order_id": "A-100", "amount_cents": 4250})
    assert json.loads(again) == {"refund_id": "R-1", "order_id": "A-100", "amount_cents": 4250}
    assert len(refunds) == 1


async def test_async_calls_work_for_sync_and_async_tools(safe: SafeActions) -> None:
    @tool
    async def post_note(ticket: str, text: str) -> str:
        """Post a note on a ticket."""
        return f"posted on {ticket}"

    safe.trust = TrustLevel.USER
    note = safe.tool(post_note, risk="medium")
    assert await note.ainvoke({"ticket": "T-1", "text": "hi"}) == "posted on T-1"

    sync_refund = safe.tool(refund_order, risk="medium")
    assert json.loads(await sync_refund.ainvoke({"order_id": "A-7", "amount_cents": 1}))["refund_id"] == "R-1"


def test_a_refused_call_is_an_error_for_the_model(safe: SafeActions) -> None:
    governed = safe.tool(refund_order, risk="critical")
    message = governed.invoke(
        {
            "type": "tool_call",
            "id": "c1",
            "name": "refund_order",
            "args": {"order_id": "A-1", "amount_cents": 1},
        }
    )
    assert message.status == "error"
    assert message.content.startswith("Not done: the call was denied: critical actions are not automated")
    assert refunds == []


def test_errors_of_the_tool_itself_end_the_call(safe: SafeActions) -> None:
    attempts: list[str] = []

    @tool
    def close_ticket(ticket: str) -> str:
        """Close a ticket."""
        attempts.append(ticket)
        raise ToolException("the ticket is locked")

    safe.trust = TrustLevel.USER
    governed = safe.tool(close_ticket, risk="medium")
    first = governed.invoke(
        {"type": "tool_call", "id": "c1", "name": "close_ticket", "args": {"ticket": "T-1"}}
    )
    assert first.status == "error"
    assert "the ticket is locked" in first.content
    # The call failed and nothing was made, so asking again is a new try.
    governed.invoke({"type": "tool_call", "id": "c2", "name": "close_ticket", "args": {"ticket": "T-1"}})
    assert attempts == ["T-1", "T-1"]

    handled = StructuredTool.from_function(
        func=close_ticket.func, name="close_handled", description="Close a ticket.", handle_tool_error=True
    )
    governed = safe.tool(handled, risk="medium")
    message = governed.invoke(
        {"type": "tool_call", "id": "c3", "name": "close_handled", "args": {"ticket": "T-2"}}
    )
    assert message.status == "error"
    assert "reported an error: the ticket is locked" in message.content


def test_content_and_artifact_come_back_as_they_were(safe: SafeActions) -> None:
    @tool(response_format="content_and_artifact")
    def create_invoice(customer: str) -> tuple[str, dict[str, Any]]:
        """Create an invoice."""
        return f"invoice for {customer}", {"invoice_id": "INV-1"}

    safe.trust = TrustLevel.USER
    governed = safe.tool(create_invoice, risk="medium")
    message = governed.invoke(
        {"type": "tool_call", "id": "c1", "name": "create_invoice", "args": {"customer": "Ada"}}
    )
    assert message.content == "invoice for Ada"
    assert message.artifact == {"invoice_id": "INV-1"}


def test_tools_that_need_more_than_the_models_arguments_are_refused(safe: SafeActions) -> None:
    @tool
    def with_call_id(order_id: str, tool_call_id: Annotated[str, InjectedToolCallId]) -> str:
        """Uses the tool call id."""
        return order_id

    with pytest.raises(ConfigurationError, match="takes tool_call_id, which the model does not give"):
        safe.tool(with_call_id)

    @tool
    def with_key(order_id: str, key: Annotated[str, InjectedToolArg]) -> str:
        """Passes a key on to the payments API."""
        return f"{order_id}:{key}"

    keyed = safe.tool(with_key, key_argument="key", risk="low")
    assert "key" not in keyed.tool_call_schema["properties"]
    assert keyed.invoke({"order_id": "A-1"}).startswith("A-1:act_")  # the key is the action's id

    with pytest.raises(ConfigurationError, match="governed already"):
        safe.tool(keyed)


def test_scope_from_picks_whom_a_call_acts_for(tmp_path: Path) -> None:
    def scope_from(config: RunnableConfig) -> Scope | None:
        org = (config.get("configurable") or {}).get("org")
        return Scope(tenant_id=org, principal=Principal(id="ana")) if org else None

    with SafeActions(
        f"sqlite:///{tmp_path / 'ledger.db'}", sweep_interval=None, scope_from=scope_from
    ) as safe:
        governed = safe.tool(refund_order)
        governed.invoke({"order_id": "A-1", "amount_cents": 1}, config={"configurable": {"org": "acme"}})
        governed.invoke({"order_id": "A-2", "amount_cents": 1})
        assert [request.tenant_id for request in safe.pending(tenant="acme")] == ["acme"]
        assert [request.tenant_id for request in safe.pending()] == ["default"]


def test_a_langgraph_agent_pauses_until_a_person_decides(safe: SafeActions) -> None:
    model = scripted(
        asks("find_order", {"order_id": "A-100"}, "c1"),
        asks("refund_order", {"order_id": "A-100", "amount_cents": 4250}, "c2"),
        AIMessage(content="Refunded."),
    )
    agent = create_agent(
        model, tools=[find_order, safe.tool(refund_order, interrupt=True)], checkpointer=InMemorySaver()
    )
    config: RunnableConfig = {"configurable": {"thread_id": "ticket-1"}}
    paused = agent.invoke(
        {"messages": [{"role": "user", "content": "I was charged twice for A-100."}]}, config
    )
    question = paused["__interrupt__"][0].value
    assert question["honeyguide"] == "approval"
    assert question["change"] == "call refund_order (amount_cents=4250, order_id='A-100')"
    assert refunds == []

    # Resuming before anyone decided pauses again.
    assert (
        agent.invoke(Command(resume=True), config)["__interrupt__"][0].value["approval_id"]
        == question["approval_id"]
    )

    safe.approve(question["approval_id"], by="dana")
    done = agent.invoke(Command(resume=True), config)
    assert tool_messages(done)[-1] == (
        "refund_order",
        "success",
        '{"refund_id": "R-1", "order_id": "A-100", "amount_cents": 4250}',
    )
    assert done["messages"][-1].content == "Refunded."
    assert len(refunds) == 1


def test_a_rejected_call_reaches_the_agent_as_an_error(safe: SafeActions) -> None:
    model = scripted(
        asks("refund_order", {"order_id": "A-100", "amount_cents": 4250}, "c1"),
        AIMessage(content="The refund was not approved."),
        asks("refund_order", {"order_id": "A-100", "amount_cents": 4250}, "c2"),
        AIMessage(content="It was not approved."),
    )
    agent = create_agent(model, tools=[safe.tool(refund_order, interrupt=True)], checkpointer=InMemorySaver())
    config: RunnableConfig = {"configurable": {"thread_id": "ticket-2"}}
    paused = agent.invoke({"messages": [{"role": "user", "content": "Refund A-100"}]}, config)
    safe.reject(paused["__interrupt__"][0].value["approval_id"], by="dana", comment="refunded by phone")
    done = agent.invoke(Command(resume=True), config)
    name, status, content = tool_messages(done)[-1]
    assert (name, status) == ("refund_order", "error")
    assert content.startswith("Not done: the call was rejected: rejected by dana: refunded by phone")

    # Asked again in the same thread, the answer stands: nobody is asked twice.
    again = agent.invoke({"messages": [{"role": "user", "content": "Please try again."}]}, config)
    assert "__interrupt__" not in again
    assert tool_messages(again)[-1][1:] == ("error", content)
    assert safe.pending() == []
    assert refunds == []


def test_without_interrupt_the_agent_hears_that_the_call_waits(safe: SafeActions) -> None:
    model = scripted(
        asks("refund_order", {"order_id": "A-100", "amount_cents": 4250}, "c1"),
        AIMessage(content="Your refund waits for approval."),
        asks("refund_order", {"order_id": "A-100", "amount_cents": 4250}, "c2"),
        AIMessage(content="Your refund is done."),
    )
    agent = create_agent(model, tools=[safe.tool(refund_order)], checkpointer=InMemorySaver())
    config: RunnableConfig = {"configurable": {"thread_id": "ticket-3"}}
    first = agent.invoke({"messages": [{"role": "user", "content": "Refund A-100"}]}, config)
    assert tool_messages(first)[-1][2].startswith("Not done yet")
    safe.approve(safe.pending()[0].approval_id, by="dana")
    second = agent.invoke({"messages": [{"role": "user", "content": "Is it done?"}]}, config)
    assert tool_messages(second)[-1][2] == '{"refund_id": "R-1", "order_id": "A-100", "amount_cents": 4250}'
    assert second["messages"][-1].content == "Your refund is done."
    assert len(refunds) == 1


def test_a_graph_resumed_after_a_crash_does_not_refund_twice(tmp_path: Path) -> None:
    made: list[dict[str, Any]] = []

    @tool
    def pay_refund(order_id: str, amount_cents: int, key: Annotated[str, InjectedToolArg]) -> dict[str, Any]:
        """Refund part of an order to the customer's card."""
        for refund in made:
            if refund["key"] == key:
                return refund["answer"]  # type: ignore[no-any-return]
        answer = {"refund_id": f"R-{len(made) + 1}", "order_id": order_id}
        made.append({"key": key, "answer": answer})
        return answer

    def find(key: str, arguments: dict[str, Any]) -> dict[str, Any] | None:
        return next((refund["answer"] for refund in made if refund["key"] == key), None)

    def agent_for(safe: SafeActions) -> Any:
        governed = safe.tool(pay_refund, risk="medium", key_argument="key", lookup=find)
        return create_agent(model, tools=[governed], checkpointer=checkpoints)

    url = f"sqlite:///{tmp_path / 'ledger.db'}"
    quick = PlaneSettings(claim_seconds=0.6, write_timeout=0.5)
    checkpoints = InMemorySaver()  # stands for LangGraph's database, which outlives the process
    model = scripted(
        asks("pay_refund", {"order_id": "A-100", "amount_cents": 4250}, "c1"), AIMessage("Refunded.")
    )
    config: RunnableConfig = {"configurable": {"thread_id": "ticket-9"}}

    crashed = SafeActions(url, sweep_interval=None, trust="user", settings=quick)
    crash_at("actions.after_write")  # the payments API made the refund; its answer is lost
    with pytest.raises(SimulatedCrash):
        agent_for(crashed).invoke({"messages": [{"role": "user", "content": "Refund A-100"}]}, config)
    crashed.close()
    assert len(made) == 1

    # Another process resumes the thread: LangGraph runs the tool node again.
    with SafeActions(url, sweep_interval=None, trust="user", settings=quick, wait=5) as safe:
        done = agent_for(safe).invoke(None, config)
    assert tool_messages(done)[-1] == ("pay_refund", "success", '{"refund_id": "R-1", "order_id": "A-100"}')
    assert len(made) == 1
