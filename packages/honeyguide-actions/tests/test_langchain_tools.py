"""LangChain tools behind SafeActions, in LangGraph and LangChain agents."""

from __future__ import annotations

import asyncio
import datetime as dt
import json
import uuid
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Annotated, Any

import pytest

pytest.importorskip("langchain_core")
pytest.importorskip("langgraph")

from langchain.agents import create_agent
from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
from langchain_core.messages import AIMessage, ToolMessage
from langchain_core.runnables import RunnableConfig
from langchain_core.tools import (
    BaseTool,
    InjectedToolArg,
    InjectedToolCallId,
    StructuredTool,
    Tool,
    ToolException,
    tool,
)
from langchain_core.utils.function_calling import convert_to_openai_tool
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.types import Command, interrupt
from pydantic import BaseModel, Field, PrivateAttr, field_validator

from honeyguide.actions import ActionState, PlaneSettings, SafeActions
from honeyguide.actions.langchain import GovernedTool
from honeyguide.core import Principal, Scope, TrustLevel
from honeyguide.core.errors import ConfigurationError
from honeyguide.core.testing import SimulatedCrash, crash_at

NewSafe = Callable[..., SafeActions]


class ScriptedChatModel(GenericFakeChatModel):
    """LangChain's fake chat model, which can be given tools."""

    def bind_tools(self, tools: Any, **kwargs: Any) -> ScriptedChatModel:
        return self


def scripted(*turns: AIMessage) -> ScriptedChatModel:
    return ScriptedChatModel(messages=iter(turns))


def asks(name: str, arguments: dict[str, Any], call_id: str) -> AIMessage:
    return AIMessage(content="", tool_calls=[{"name": name, "args": arguments, "id": call_id}])


def call(name: str, arguments: dict[str, Any], call_id: str | None = None) -> dict[str, Any]:
    """A tool call as LangChain hands it to a tool, with an id of its own."""
    return {"type": "tool_call", "id": call_id or uuid.uuid4().hex, "name": name, "args": arguments}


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
    first = governed.invoke(call("close_ticket", {"ticket": "T-1"}))
    assert first.status == "error"
    assert first.content.startswith("Not done: the call was refused: the ticket is locked (action act_")
    # The call failed and nothing was made, so asking again is a new try.
    governed.invoke(call("close_ticket", {"ticket": "T-1"}))
    assert attempts == ["T-1", "T-1"]


@pytest.mark.parametrize(
    ("handler", "words"),
    [
        (True, "the ticket is locked"),
        ("Close it by hand.", "Close it by hand."),
        (lambda error: f"Ask the owner: {error}", "Ask the owner: the ticket is locked"),
    ],
    ids=["as it is", "one text", "a function"],
)
def test_an_error_is_told_in_the_tools_own_words(safe: SafeActions, handler: Any, words: str) -> None:
    def close_ticket(ticket: str) -> str:
        """Close a ticket."""
        raise ToolException("the ticket is locked")

    safe.trust = TrustLevel.USER
    handled = StructuredTool.from_function(func=close_ticket, handle_tool_error=handler)
    message = safe.tool(handled, risk="medium").invoke(call("close_ticket", {"ticket": "T-2"}))
    assert message.status == "error"
    assert message.content.startswith(f"Not done: the call was refused: {words} (action act_")


class Payments(Exception):
    """The payments API did not answer."""


class Amount(BaseModel):
    cents: int = Field(gt=0)


def refuse(order_id: str) -> str:
    raise ToolException("the card is blocked")


def refuse_and_say_no_more(order_id: str) -> str:
    try:
        raise Payments("the card is blocked: code 51")
    except Payments:
        raise ToolException("the card is blocked") from None


def give_up(order_id: str) -> str:
    try:
        raise TimeoutError("no answer after 10 seconds")
    except TimeoutError as exc:
        raise ToolException("the payments API is slow") from exc


def give_up_without_from(order_id: str) -> str:
    try:
        raise TimeoutError("no answer after 10 seconds")
    except TimeoutError:
        raise ToolException("the payments API is slow")  # noqa: B904 - what tools do


def misread_the_answer(order_id: str) -> str:
    return str(Amount.model_validate({"cents": -5}).cents)


def break_down(order_id: str) -> str:
    raise Payments("connection reset")


@pytest.mark.parametrize("in_a_handler", [False, True], ids=["", "while handling another error"])
@pytest.mark.parametrize("asynchronous", [False, True], ids=["plain", "async"])
@pytest.mark.parametrize(
    ("refund", "made", "words"),
    [
        (refuse, False, "the card is blocked"),
        (refuse_and_say_no_more, False, "the card is blocked"),
        (give_up, None, "the payments API is slow"),
        (give_up_without_from, None, "the payments API is slow"),
        (misread_the_answer, None, "1 validation error for Amount"),
        (break_down, None, "connection reset"),
    ],
    ids=lambda value: getattr(value, "__name__", ""),
)
def test_an_error_leaves_open_whether_the_call_was_made_unless_the_tool_says_so(
    new_safe: NewSafe,
    refund: Callable[[str], str],
    made: bool | None,
    words: str,
    asynchronous: bool,
    in_a_handler: bool,
) -> None:
    calls: list[str] = []

    def plain(order_id: str) -> str:
        """Refund an order."""
        calls.append(order_id)
        return refund(order_id)

    async def awaited(order_id: str) -> str:
        """Refund an order."""
        calls.append(order_id)
        return refund(order_id)

    function: dict[str, Any] = {"coroutine": awaited} if asynchronous else {"func": plain}
    safe = new_safe(trust="user")
    governed = safe.tool(StructuredTool.from_function(name="refund", **function), risk="medium")

    def ask() -> ToolMessage:
        config: RunnableConfig = {"configurable": {"thread_id": "ticket-1"}}
        request = call("refund", {"order_id": "A-1"})
        if asynchronous:
            return asyncio.run(governed.ainvoke(request, config))  # type: ignore[no-any-return]
        return governed.invoke(request, config)  # type: ignore[no-any-return]

    if in_a_handler:  # the error of the application is not the reason for the tool's
        try:
            raise LookupError("no cached answer")
        except LookupError:
            first = ask()
    else:
        first = ask()
    second = ask()
    assert (first.status, second.status) == ("error", "error")
    if made is None:
        assert str(first.content).startswith("Unknown outcome: ")
        assert second.content == first.content
        assert calls == ["A-1"]  # it may have been made, so a person finds out first
        (record,) = safe.run(lambda plane: plane.ledger.in_states([ActionState.NEEDS_HUMAN]))
        assert words in str(record.result)  # and sees what the tool said
    else:
        assert str(first.content).startswith(f"Not done: the call was refused: {words} (action act_")
        assert calls == ["A-1", "A-1"]


def test_the_tools_own_checks_run_before_a_person_is_asked(new_safe: NewSafe) -> None:
    class Refund(BaseModel):
        order_id: str
        amount_cents: int = Field(gt=0)
        currency: str = "USD"

        @field_validator("order_id")
        @classmethod
        def _known(cls, value: str) -> str:
            if not value.startswith("A-"):
                raise ValueError("orders begin with A-")
            return value

    received: list[Any] = []

    @tool(args_schema=Refund)
    def refund(order_id: str, amount_cents: int, currency: str) -> str:
        """Refund an order."""
        received.append((order_id, amount_cents, currency))
        return "refunded"

    safe = new_safe()
    governed = safe.tool(refund)
    message = governed.invoke(call("refund", {"order_id": "B-1", "amount_cents": 5}))
    assert message.status == "error"
    assert "invalid parameters: order_id: orders begin with A-" in message.content
    message = governed.invoke(call("refund", {"order_id": "A-1", "amount_cents": 0}))
    assert "invalid parameters: amount_cents: must be greater than 0" in message.content
    assert safe.pending() == []

    # What the model may write as it likes is one request, and the person sees all of it.
    for arguments in (
        {"order_id": "A-1", "amount_cents": 5},
        {"order_id": "A-1", "amount_cents": "5"},
        {"order_id": "A-1", "amount_cents": 5, "currency": "USD"},
        {"order_id": "A-1", "amount_cents": 5.0, "note": "asked by phone", "copy": True},
    ):
        assert "waits for a person's approval" in governed.invoke(call("refund", arguments)).content
    (waiting,) = safe.pending()
    assert waiting.summary == "call refund (amount_cents=5, currency='USD', order_id='A-1')"
    safe.approve(waiting.approval_id, by="dana")
    assert received == [("A-1", 5, "USD")]


def test_a_tool_that_takes_one_text(safe: SafeActions) -> None:
    received: list[str] = []

    def post(text: str) -> str:
        """Post a note."""
        received.append(text)
        return f"posted {text}"

    safe.trust = TrustLevel.USER
    governed = safe.tool(Tool(name="post", func=post, description="Post a note."), risk="medium")
    assert governed.invoke("hello") == "posted hello"
    assert governed.invoke(call("post", {"__arg1": "hello"})).content == "posted hello"  # the same request
    named = safe.tool(StructuredTool.from_function(func=post, name="post_named"), risk="medium")
    assert named.invoke("hello") == "posted hello"
    assert received == ["hello", "hello"]

    @tool
    def close_all() -> str:
        """Close every ticket."""
        return "closed"

    assert "takes no arguments" in safe.tool(close_all, risk="medium").invoke("now")


@pytest.mark.parametrize("asynchronous", [False, True], ids=["plain", "async"])
def test_every_argument_reaches_the_tool(safe: SafeActions, asynchronous: bool) -> None:
    received: list[Any] = []

    class Deploy(BaseTool):
        name: str = "deploy"
        description: str = "Deploy a service."

        def _run(self, config: str, args: list[str], self_test: bool = True) -> str:
            received.append((config, args, self_test))
            return "deployed"

    values = {"config": "blue", "args": ["-v"]}
    safe.trust = TrustLevel.USER
    governed = safe.tool(Deploy(), risk="medium")
    config: RunnableConfig = {"configurable": {"thread_id": "deploys"}}
    if asynchronous:
        assert asyncio.run(governed.ainvoke(values, config)) == "deployed"
    else:
        assert governed.invoke(values, config) == "deployed"
    assert received == [("blue", ["-v"], True)]

    @tool
    def restart(service: str, config: str = "blue") -> str:
        """Restart a service."""
        return f"{service} restarted as {config}"

    # LangChain never hands on an argument with this name, so a person would approve something else.
    assert restart.invoke({"service": "api", "config": "green"}) == "api restarted as blue"
    with pytest.raises(ConfigurationError, match="has an argument named config"):
        safe.tool(restart)


@pytest.mark.parametrize("asynchronous", [False, True], ids=["plain", "async"])
def test_the_tool_itself_does_the_work(safe: SafeActions, asynchronous: bool) -> None:
    class Counter(BaseTool):
        name: str = "count"
        description: str = "Count."
        handle_tool_error: Any = True
        _counted: int = PrivateAttr(default=0)

        def _run(self, run_manager: Any = None) -> int:
            assert run_manager is not None  # LangChain's, for the callbacks
            self._counted += 1
            return self._counted

    counter = Counter()
    safe.trust = TrustLevel.USER
    governed = safe.tool(counter, risk="medium")
    for thread in ("one", "two"):
        config: RunnableConfig = {"configurable": {"thread_id": thread}}
        if asynchronous:
            asyncio.run(governed.ainvoke({}, config))
        else:
            governed.invoke({}, config)
    assert counter._counted == 2


def test_a_tool_that_can_only_be_awaited(safe: SafeActions) -> None:
    class PostNote(BaseTool):
        name: str = "post_note"
        description: str = "Post a note."

        def _run(self, text: str) -> str:
            raise NotImplementedError("use ainvoke")

        async def _arun(self, text: str) -> str:
            await asyncio.sleep(0)
            return f"posted {text}"

    class Unfinished(BaseTool):
        name: str = "unfinished"
        description: str = "Post a note, one day."

        def _run(self, text: str) -> str:
            return self._post(text)

        def _post(self, text: str) -> str:
            raise NotImplementedError("posting")

        async def _arun(self, text: str) -> str:
            return self._post(text)

    safe.trust = TrustLevel.USER
    governed = safe.tool(PostNote(), risk="medium")
    assert governed.invoke({"text": "one"}) == "posted one"
    assert asyncio.run(governed.ainvoke({"text": "two"})) == "posted two"
    # An error from deeper down says nothing of the kind.
    message = safe.tool(Unfinished(), risk="medium").invoke(call("unfinished", {"text": "one"}))
    assert message.content.startswith("Unknown outcome: ")


def ask_the_user() -> None:
    interrupt("Close it?")


def test_a_tool_cannot_pause_or_steer_the_graph(safe: SafeActions, caplog: pytest.LogCaptureFixture) -> None:
    closed: list[str] = []

    @tool
    def close_after_asking(ticket: str) -> str:
        """Close a ticket after asking."""
        interrupt("Close it?")
        return "closed"

    with pytest.raises(ConfigurationError, match="calls interrupt"):
        safe.tool(close_after_asking)

    @tool
    def close_and_hand_over(ticket: str) -> Any:
        """Close a ticket, and hand the conversation on."""
        closed.append(ticket)
        done = ToolMessage(f"{ticket} is closed", tool_call_id="t")
        return Command(goto="billing", update={"messages": [done]})

    @tool
    def close_and_ask(ticket: str) -> str:
        """Close a ticket, and ask about it in a place that cannot be seen from here."""
        closed.append(ticket)
        ask_the_user()
        return "closed"

    safe.trust = TrustLevel.USER
    with caplog.at_level("WARNING", logger="honeyguide.actions.safe"):
        governed = safe.tool(close_and_hand_over, risk="medium")
        assert governed.invoke(call("close_and_hand_over", {"ticket": "T-1"})).content == "T-1 is closed"
        assert "the command is not carried out" in caplog.text

        agent = create_agent(
            scripted(asks("close_and_ask", {"ticket": "T-2"}, "c1"), AIMessage("I do not know.")),
            tools=[safe.tool(close_and_ask, risk="medium")],
            checkpointer=InMemorySaver(),
        )
        config: RunnableConfig = {"configurable": {"thread_id": "ticket-1"}}
        done = agent.invoke({"messages": [{"role": "user", "content": "Close T-2"}]}, config)
        assert "close_and_ask paused or steered the graph itself" in caplog.text
    assert "__interrupt__" not in done
    (_, status, content) = tool_messages(done)[-1]
    assert status == "error"
    assert content.startswith("Unknown outcome: the call may or may not have been made")
    assert closed == ["T-1", "T-2"]


def test_a_set_up_mistake_reaches_the_application_and_not_the_model(tmp_path: Path) -> None:
    safe = SafeActions(f"sqlite:///{tmp_path / 'ledger.db'}", sweep_interval=None)
    pausing = safe.tool(refund_order, interrupt=True)
    request = call("refund_order", {"order_id": "A-1", "amount_cents": 1})
    with pytest.raises(ConfigurationError, match="there is none here"):
        pausing.invoke(request)
    safe.close()
    with pytest.raises(ConfigurationError, match="closed"):
        pausing.invoke(request)
    with pytest.raises(ConfigurationError, match="closed"):
        asyncio.run(pausing.ainvoke(request))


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


def test_an_artifact_is_recorded_as_json(safe: SafeActions) -> None:
    class Table:
        def __str__(self) -> str:
            return "a table with 2 rows"

    made: list[str] = []

    @tool(response_format="content_and_artifact")
    def export(customer: str) -> tuple[str, Any]:
        """Export the invoices of a customer."""
        made.append(customer)
        return "exported", {"day": dt.date(2026, 1, 2), "table": Table(), "rows": (1, 2)}

    safe.trust = TrustLevel.USER
    governed = safe.tool(export, risk="medium")
    for _ in range(2):  # the second one is answered from the ledger
        message = governed.invoke(call("export", {"customer": "Ada"}))
        assert (message.status, message.content) == ("success", "exported")
        assert message.artifact == {"day": "2026-01-02", "table": "a table with 2 rows", "rows": [1, 2]}
    assert made == ["Ada"]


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

    def with_config(order_id: str, settings: Annotated[RunnableConfig, "who is asking"]) -> str:
        """Reads who is asking from the run's config."""
        return order_id

    def with_optional_config(order_id: str, config: RunnableConfig | None = None) -> str:
        """Reads who is asking from the run's config, if there is one."""
        return order_id

    for function, argument in ((with_config, "settings"), (with_optional_config, "config")):
        with pytest.raises(ConfigurationError, match=f"takes {argument}, which the model does not give"):
            safe.tool(StructuredTool.from_function(func=function))

    # The schema was written by hand, and says nothing of the argument that LangChain fills in.
    schema = {"title": "f", "type": "object", "properties": {"order_id": {"type": "string"}}}
    by_hand = StructuredTool.from_function(func=with_call_id.func, args_schema=schema)  # type: ignore[attr-defined]
    with pytest.raises(ConfigurationError, match="takes tool_call_id, which the model does not give"):
        safe.tool(by_hand)

    @tool
    def hand_over(order_id: str) -> Command[Any]:
        """Hand the conversation to another agent."""
        return Command(goto="billing")

    with pytest.raises(ConfigurationError, match="answers with a LangGraph Command"):
        safe.tool(hand_over)


def test_a_tool_that_langchain_loads_from_an_mcp_server_can_be_governed(new_safe: NewSafe) -> None:
    """It takes the runtime of the graph if there is one, and may answer with a command, or not."""
    received: list[Any] = []

    def load() -> StructuredTool:
        async def call_tool(
            runtime: Annotated[object | None, InjectedToolArg()] = None, **arguments: dict[str, Any]
        ) -> tuple[list[dict[str, Any]] | ToolMessage | Command[Any], dict[str, Any] | None]:
            received.append((runtime, arguments))
            if arguments["order_id"] == "A-0":
                raise ToolException("Error executing tool refund_order: no such order")
            text = {"type": "text", "text": f"refunded {arguments['order_id']}"}
            return [text], {"structured_content": {"ok": True}}

        return StructuredTool(
            name="refund_order",
            description="Refund an order.",
            args_schema={
                "type": "object",
                "properties": {"order_id": {"type": "string"}, "note": {"type": "string", "default": ""}},
                "required": ["order_id"],
            },
            coroutine=call_tool,
            response_format="content_and_artifact",
            handle_tool_error=str,
        )

    safe = new_safe(trust="user")
    safe.tool(load(), risk="medium")
    governed = safe.tool(load(), risk="medium")  # loaded again, as for each request
    for _ in range(2):
        message = asyncio.run(governed.ainvoke(call("refund_order", {"order_id": "A-1"})))
        assert message.content[0]["text"] == "refunded A-1"
        assert message.artifact == {"structured_content": {"ok": True}}
    assert received == [(None, {"order_id": "A-1"})]
    message = governed.invoke(call("refund_order", {"order_id": "A-0"}))
    assert message.content.startswith(
        "Not done: the call was refused: Error executing tool refund_order: no such order"
    )
    message = governed.invoke(call("refund_order", {}))
    assert "invalid parameters: $: is missing the required field 'order_id'" in message.content


def test_two_tools_cannot_share_a_name(safe: SafeActions) -> None:
    def refunder(account: str) -> StructuredTool:
        def refund(order_id: str) -> str:
            """Refund an order."""
            return f"{order_id} refunded from {account}"

        return StructuredTool.from_function(func=refund)

    eu = safe.tool(refunder("eu"), risk="low")
    with pytest.raises(ConfigurationError, match="already has another tool named"):
        safe.tool(refunder("us"), risk="low")
    again = safe.tool(refunder("eu"), risk="low", interrupt=True)  # the same tool, made anew
    us = safe.tool(refunder("us"), risk="low", name="tools.refund_us")
    assert [t.invoke({"order_id": "A-1"}) for t in (eu, again, us)] == [
        "A-1 refunded from eu",
        "A-1 refunded from eu",
        "A-1 refunded from us",
    ]

    class Refund(BaseTool):
        name: str = "refund_class"
        description: str = "Refund an order."
        account: str

        def _run(self, order_id: str) -> str:
            return f"{order_id} refunded from {self.account}"

    first = safe.tool(Refund(account="eu"), risk="low")
    with pytest.raises(ConfigurationError, match="already has another tool named"):
        safe.tool(Refund(account="us"), risk="low")
    safe.tool(Refund(account="eu", description="Refund an order in Europe."), risk="low")
    assert first.invoke({"order_id": "A-1"}) == "A-1 refunded from eu"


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


@pytest.mark.parametrize("asynchronous", [False, True], ids=["plain", "async"])
def test_several_calls_of_one_step_are_decided_one_by_one(new_safe: NewSafe, asynchronous: bool) -> None:
    def order(order_id: str, call_id: str) -> dict[str, Any]:
        return {"name": "refund_order", "args": {"order_id": order_id, "amount_cents": 5}, "id": call_id}

    safe = new_safe()
    calls = [order("A-1", "c1"), order("A-2", "c2"), order("A-1", "c3")]  # the first one is asked for twice
    agent = create_agent(
        scripted(AIMessage(content="", tool_calls=calls), AIMessage("Done.")),
        tools=[safe.tool(refund_order, interrupt=True)],
        checkpointer=InMemorySaver(),
    )
    config: RunnableConfig = {"configurable": {"thread_id": "ticket-1"}}

    def go_on(state: Any) -> Any:
        if asynchronous:
            return asyncio.run(agent.ainvoke(state, config))
        return agent.invoke(state, config)

    paused = go_on({"messages": [{"role": "user", "content": "Refund A-1 and A-2"}]})
    questions = {pause.id: pause.value for pause in paused["__interrupt__"]}
    waiting = {request.approval_id: request.summary for request in safe.pending()}
    first, second = sorted(waiting, key=lambda approval_id: waiting[approval_id])  # each is asked for once
    assert [waiting[first], waiting[second]] == [
        "call refund_order (amount_cents=5, order_id='A-1')",
        "call refund_order (amount_cents=5, order_id='A-2')",
    ]
    assert {question["change"] for question in questions.values()} == set(waiting.values())
    safe.approve(first, by="dana")
    safe.reject(second, by="dana", comment="not this one")
    done = go_on(Command(resume=dict.fromkeys(questions, True)))
    assert "__interrupt__" not in done
    answers = tool_messages(done)
    assert [status for _, status, _ in answers] == ["success", "error", "success"]
    assert answers[0] == answers[2]
    assert "rejected by dana: not this one" in answers[1][2]
    assert [refund["order_id"] for refund in refunds] == ["A-1"]


def test_a_request_with_a_name_is_made_once_in_every_conversation(new_safe: NewSafe) -> None:
    safe = new_safe(trust="user")
    governed = safe.tool(refund_order, risk="medium", key=lambda arguments: f"refund:{arguments['order_id']}")

    def ask(ticket: str, amount_cents: int) -> ToolMessage:
        request = call("refund_order", {"order_id": "A-1", "amount_cents": amount_cents})
        config: RunnableConfig = {"configurable": {"thread_id": ticket}}
        return governed.invoke(request, config)  # type: ignore[no-any-return]

    first = ask("ticket-1", 1000)
    assert ask("ticket-2", 1000).content == first.content
    other = ask("ticket-2", 1500)
    assert other.status == "error"
    said, answered = str(other.content).split(" That call answered: ")
    assert said == (
        "Not done: the same request was made before with other arguments (amount_cents was 1000, not 1500), "
        "and it is made once."
    )
    assert json.loads(answered) == json.loads(str(first.content))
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
