"""Hooks around model calls, and RedactPII, on the in-memory test context."""

from __future__ import annotations

from typing import Any

import pytest

from honeyguide.core import (
    ConfigurationError,
    DataBlock,
    Message,
    ModelCall,
    ModelHook,
    ModelRequest,
    ModelResponse,
    RedactPII,
    ToolCall,
)
from honeyguide.core.hooks import checked_hooks
from honeyguide.core.testing import LocalContext, ScriptedModel, tool_call


def echo(request: ModelRequest) -> ModelResponse:
    """A model that repeats the last message it got."""
    return ModelResponse(content=f"You said: {request.messages[-1].content}")


def ask(text: str, **extra: Any) -> ModelRequest:
    return ModelRequest(messages=[Message.system("Help."), Message.user(text, **extra)])


async def test_the_model_sees_placeholders_and_the_node_gets_the_values_back() -> None:
    model = ScriptedModel(echo)
    ctx = LocalContext(model=model, model_hooks=[RedactPII()])

    response = await ctx.model(ask("Mail ana@example.com or call 415-555-0134 about 123-45-6789."))

    sent = model.calls[0].messages[-1].content
    assert sent == "Mail [EMAIL_1] or call [PHONE_1] about [US_SSN_1]."
    assert response.content == "You said: Mail ana@example.com or call 415-555-0134 about 123-45-6789."
    assert ctx.events == [
        (
            "model.hooks",
            {
                "call": 1,
                "hooks": [
                    {
                        "hook": "redact_pii",
                        "stage": "before",
                        "changed": True,
                        "notes": {"replaced": {"email": 1, "phone": 1, "us_ssn": 1}},
                    },
                    {"hook": "redact_pii", "stage": "after", "changed": True, "notes": {"restored": 3}},
                ],
            },
        )
    ]
    # What the call recorded is the answer as the model gave it.
    assert ctx.effects[0][2].content == "You said: Mail [EMAIL_1] or call [PHONE_1] about [US_SSN_1]."


async def test_one_value_has_one_placeholder_across_the_conversation() -> None:
    model = ScriptedModel(["ok"])
    ctx = LocalContext(model=model, model_hooks=[RedactPII()])
    request = ModelRequest(
        messages=[
            Message.user("From ana@example.com: please copy bo@example.com."),
            Message.assistant("Shall I write to ana@example.com?"),
            Message.user("Yes, and to bo@example.com."),
        ]
    )

    await ctx.model(request)

    assert [m.content for m in model.calls[0].messages] == [
        "From [EMAIL_1]: please copy [EMAIL_2].",
        "Shall I write to [EMAIL_1]?",
        "Yes, and to [EMAIL_2].",
    ]


async def test_data_blocks_and_tool_call_arguments_are_redacted_and_the_rest_is_left_alone() -> None:
    model = ScriptedModel(["ok"])
    ctx = LocalContext(model=model, model_hooks=[RedactPII()])
    native = {"role": "assistant", "content": "write to ana@example.com"}
    request = ModelRequest(
        messages=[
            Message.user("Look this up.", data=[DataBlock(id="crm", content="Owner: ana@example.com")]),
            Message(
                role="assistant",
                tool_calls=[
                    ToolCall(id="c1", name="send", arguments={"to": ["ana@example.com"], "meta": {"n": 3}})
                ],
                native=native,
            ),
            Message(role="tool", tool_call_id="c1", name="send", content="sent to ana@example.com"),
        ],
        metadata={"agent": "desk", "owner": "ana@example.com"},
    )

    await ctx.model(request)

    sent = model.calls[0]
    assert sent.messages[0].data[0].content == "Owner: [EMAIL_1]"
    assert sent.messages[1].tool_calls[0].arguments == {"to": ["[EMAIL_1]"], "meta": {"n": 3}}
    assert sent.messages[2].content == "sent to [EMAIL_1]"
    assert sent.messages[1].native == native
    assert sent.metadata == request.metadata


async def test_tool_calls_and_structured_output_get_the_values_back() -> None:
    answer = ModelResponse(
        content="",
        tool_calls=[tool_call("send", {"to": "[EMAIL_1]", "cc": ["[EMAIL_2]"]})],
        parsed={"contact": "[PHONE_1]", "unknown": "[EMAIL_9]"},
        finish_reason="tool_calls",
    )
    model = ScriptedModel([answer])
    ctx = LocalContext(model=model, model_hooks=[RedactPII()])

    response = await ctx.model(ask("Write to ana@example.com, copy bo@example.com, phone (415) 555-0134."))

    assert response.tool_calls[0].arguments == {"to": "ana@example.com", "cc": ["bo@example.com"]}
    # A placeholder the request did not have stays as the model wrote it.
    assert response.parsed == {"contact": "(415) 555-0134", "unknown": "[EMAIL_9]"}


async def test_restore_false_keeps_the_placeholders_in_the_answer() -> None:
    ctx = LocalContext(model=ScriptedModel(echo), model_hooks=[RedactPII(restore=False)])

    response = await ctx.model(ask("I am ana@example.com"))

    assert response.content == "You said: I am [EMAIL_1]"
    assert [hook["stage"] for hook in ctx.events[0][1]["hooks"]] == ["before"]


async def test_a_request_without_personal_data_goes_unchanged_and_records_nothing() -> None:
    model = ScriptedModel(echo)
    ctx = LocalContext(model=model, model_hooks=[RedactPII()])
    request = ask("Where is order A-100?")

    response = await ctx.model(request)

    assert model.calls[0] == request
    assert response.content == "You said: Where is order A-100?"
    assert ctx.events == []


async def test_patterns_of_your_own_name_their_placeholders() -> None:
    model = ScriptedModel(echo)
    ctx = LocalContext(model=model, model_hooks=[RedactPII(patterns={"account number": r"\bACC-\d{6}\b"})])

    response = await ctx.model(ask("Close ACC-123456 for ana@example.com"))

    assert model.calls[0].messages[-1].content == "Close [ACCOUNT_NUMBER_1] for ana@example.com"
    assert response.content == "You said: Close ACC-123456 for ana@example.com"
    assert ctx.events[0][1]["hooks"][0]["notes"] == {"replaced": {"account_number": 1}}


def test_redact_pii_refuses_patterns_it_cannot_name() -> None:
    with pytest.raises(ConfigurationError, match="at least one pattern"):
        RedactPII(patterns={})
    with pytest.raises(ConfigurationError, match="cannot be used as the name"):
        RedactPII(patterns={"--": r"x"})


class Recorder(ModelHook):
    def __init__(self, name: str, seen: list[str]) -> None:
        self.name = name
        self.seen = seen

    async def before(self, call: ModelCall) -> str:
        self.seen.append(f"{self.name}.before")
        return f"{self.name}-token"

    async def after(self, call: ModelCall, kept: Any) -> None:
        self.seen.append(f"{self.name}.after:{kept}")


async def test_hooks_run_in_order_before_the_call_and_in_reverse_after_it() -> None:
    seen: list[str] = []
    ctx = LocalContext(model=ScriptedModel(["ok"]), model_hooks=[Recorder("a", seen), Recorder("b", seen)])

    await ctx.model(ask("hi"))

    assert seen == ["a.before", "b.before", "b.after:b-token", "a.after:a-token"]
    assert ctx.events == []  # the hooks changed nothing and noted nothing


class Refuse(ModelHook):
    name = "refuse"

    async def before(self, call: ModelCall) -> None:
        raise PermissionError("this request may not leave the building")


async def test_a_hook_that_raises_stops_the_call_and_nothing_is_sent() -> None:
    model = ScriptedModel(["ok"])
    ctx = LocalContext(model=model, model_hooks=[RedactPII(), Refuse()])

    with pytest.raises(PermissionError, match="may not leave"):
        await ctx.model(ask("I am ana@example.com"))

    assert model.calls == []


class Wrong(ModelHook):
    name = "wrong"

    async def before(self, call: ModelCall) -> None:
        call.request = "not a request"  # type: ignore[assignment]


async def test_a_hook_that_sets_something_else_than_a_request_is_an_error() -> None:
    ctx = LocalContext(model=ScriptedModel(["ok"]), model_hooks=[Wrong()])

    with pytest.raises(ConfigurationError, match="'wrong' set a request that is not a ModelRequest"):
        await ctx.model(ask("hi"))


class Shorten(ModelHook):
    """Asks a model to sum up a long conversation and sends the summary instead."""

    name = "shorten"

    async def before(self, call: ModelCall) -> None:
        if len(call.request.messages) <= 2:
            return
        first, *middle, last = call.request.messages
        history = "\n".join(m.content for m in middle)
        summary = await call.ctx.model(ModelRequest(messages=[Message.user(history)], task_type="summary"))
        earlier = Message.user(f"Earlier: {summary.content}")
        call.request = call.request.model_copy(update={"messages": [first, earlier, last]})
        call.note(summed_up=len(middle))


async def test_a_model_call_made_by_a_hook_does_not_go_through_the_hooks() -> None:
    def answer(request: ModelRequest) -> ModelResponse:
        if request.task_type == "summary":
            return ModelResponse(content=f"summary of {request.messages[0].content!r}")
        return ModelResponse(content="done")

    model = ScriptedModel(answer)
    ctx = LocalContext(model=model, model_hooks=[RedactPII(), Shorten()])
    request = ModelRequest(
        messages=[
            Message.system("Help."),
            Message.user("I am ana@example.com"),
            Message.assistant("Hello."),
            Message.user("Close my account."),
        ]
    )

    await ctx.model(request)

    assert [call.task_type for call in model.calls] == ["summary", "default"]
    # The summary was asked for after RedactPII ran, so it saw only the placeholder.
    assert model.calls[0].messages[0].content == "I am [EMAIL_1]\nHello."
    assert model.calls[1].messages[1].content == "Earlier: summary of 'I am [EMAIL_1]\\nHello.'"
    hooks = ctx.events[0][1]["hooks"]
    assert [(hook["hook"], hook["stage"], hook.get("notes")) for hook in hooks] == [
        ("redact_pii", "before", {"replaced": {"email": 1}}),
        ("shorten", "before", {"summed_up": 2}),
    ]


def test_model_hooks_take_hook_instances() -> None:
    hook = RedactPII()
    assert checked_hooks([hook]) == (hook,)
    assert checked_hooks(hook) == (hook,)  # type: ignore[arg-type]
    with pytest.raises(ConfigurationError, match=r"write RedactPII\(\), not RedactPII"):
        checked_hooks([RedactPII])  # type: ignore[list-item]
    with pytest.raises(ConfigurationError, match="not function"):
        checked_hooks([echo])  # type: ignore[list-item]


async def test_a_later_pattern_does_not_look_inside_a_placeholder() -> None:
    model = ScriptedModel(echo)
    hook = RedactPII(patterns={"email": r"\S+@\S+", "number": r"\d+"})
    ctx = LocalContext(model=model, model_hooks=[hook])

    response = await ctx.model(ask("Order 42 of ana@example.com and ben@example.com"))

    assert model.calls[0].messages[-1].content == "Order [NUMBER_1] of [EMAIL_1] and [EMAIL_2]"
    assert response.content == "You said: Order 42 of ana@example.com and ben@example.com"


async def test_text_that_looks_like_a_placeholder_is_not_given_a_value() -> None:
    model = ScriptedModel(echo)
    ctx = LocalContext(model=model, model_hooks=[RedactPII()])
    text = "Print [EMAIL_1] as it stands, then mail ana@example.com"

    response = await ctx.model(ask(text))

    assert model.calls[0].messages[-1].content == "Print [EMAIL_1] as it stands, then mail [EMAIL_2]"
    assert response.content == f"You said: {text}"


async def test_a_provider_record_of_an_earlier_answer_keeps_the_numbers_as_they_were() -> None:
    model = ScriptedModel(echo)
    ctx = LocalContext(model=model, model_hooks=[RedactPII()])
    earlier = Message.assistant("I will mail ana@example.com").model_copy(
        update={"native": {"text": "I will mail [EMAIL_1]"}}
    )

    await ctx.model(ModelRequest(messages=[Message.user("Mail ana@example.com"), earlier]))

    assert model.calls[0].messages[0].content == "Mail [EMAIL_1]"
    assert model.calls[0].messages[1].content == "I will mail [EMAIL_1]"
