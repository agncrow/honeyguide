"""The adapter for OpenAI-compatible servers, against a mocked HTTP transport."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator, Callable
from typing import Any

import httpx
import pytest

from honeyguide.core.errors import ConfigurationError, PermanentError, RateLimitedError, TransientError
from honeyguide.core.llm import (
    DataBlock,
    EmbeddingRequest,
    Message,
    ModelRequest,
    ModelResponse,
    TokenUsage,
    ToolCall,
    ToolSpec,
)
from honeyguide.core.scope import Scope
from honeyguide.routing import ModelCatalog, ModelSpec, OpenAICompatibleProvider, ProviderAccessError, Router

MODEL = ModelSpec(id="small", provider="local", api_model="org/small-chat-v1")
ASK = ModelRequest(messages=[Message.user("Is the invoice paid?")])
LABEL = {"type": "object", "properties": {"label": {"type": "string"}}, "required": ["label"]}

Handler = Callable[[httpx.Request], httpx.Response]


def completion(content: str | None = "Yes, on Monday.", **fields: Any) -> dict[str, Any]:
    message: dict[str, Any] = {"role": "assistant", "content": content}
    if "tool_calls" in fields:
        message["tool_calls"] = fields.pop("tool_calls")
    return {
        "id": "chatcmpl-1",
        "choices": [{"index": 0, "message": message, "finish_reason": fields.pop("finish_reason", "stop")}],
        "usage": fields.pop("usage", {"prompt_tokens": 12, "completion_tokens": 5, "total_tokens": 17}),
        **fields,
    }


class Server:
    """Records what the adapter sends and answers with whatever the test queued."""

    def __init__(self, *answers: httpx.Response | Exception | dict[str, Any]) -> None:
        self.requests: list[httpx.Request] = []
        self.answers = list(answers)

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        answer = self.answers.pop(0) if self.answers else completion()
        if isinstance(answer, Exception):
            raise answer
        if isinstance(answer, dict):
            return httpx.Response(200, json=answer)
        return answer

    @property
    def body(self) -> dict[str, Any]:
        return json.loads(self.requests[-1].content)  # type: ignore[no-any-return]


def provider_for(server: Server, **settings: Any) -> OpenAICompatibleProvider:
    client = httpx.AsyncClient(transport=httpx.MockTransport(server))
    return OpenAICompatibleProvider("local", base_url="http://models.test/v1/", client=client, **settings)


def sse(*events: dict[str, Any] | str) -> httpx.Response:
    lines = [f"data: {event if isinstance(event, str) else json.dumps(event)}\n\n" for event in events]
    return httpx.Response(200, content="".join(lines).encode(), headers={"content-type": "text/event-stream"})


def text_piece(text: str, **choice: Any) -> dict[str, Any]:
    return {"choices": [{"delta": {"content": text}, **choice}]}


def call_piece(finish_reason: str | None = None, **call: Any) -> dict[str, Any]:
    return {"choices": [{"delta": {"tool_calls": [call]}, "finish_reason": finish_reason}]}


async def streamed(answer: httpx.Response, **settings: Any) -> tuple[list[str], ModelResponse]:
    """The pieces of a streamed answer and the response at its end."""
    deltas = [delta async for delta in provider_for(Server(answer), **settings).stream(MODEL, ASK)]
    assert deltas[-1].response is not None
    assert deltas[-1].tool_calls == deltas[-1].response.tool_calls
    return [delta.content for delta in deltas[:-1]], deltas[-1].response


# -- requests ----------------------------------------------------------------------------------


async def test_a_plain_request_is_sent_in_the_chat_completions_format() -> None:
    server = Server()
    provider = provider_for(server, api_key="secret-key", headers={"X-Team": "revops"})
    response = await provider.complete(MODEL, ASK)

    sent = server.requests[0]
    assert (sent.method, str(sent.url)) == ("POST", "http://models.test/v1/chat/completions")
    assert sent.headers["authorization"] == "Bearer secret-key"
    assert sent.headers["x-team"] == "revops"
    assert server.body == {
        "model": "org/small-chat-v1",
        "messages": [{"role": "user", "content": "Is the invoice paid?"}],
    }
    assert response.content == "Yes, on Monday."
    assert response.finish_reason == "stop"
    assert response.usage == TokenUsage(input_tokens=12, output_tokens=5)
    assert (response.model, response.provider) == ("small", "local")
    assert response.cost_usd == 0, "pricing is the router's job"


async def test_conversations_with_tools_and_data_are_translated() -> None:
    server = Server()
    provider = provider_for(server)
    request = ModelRequest(
        messages=[
            Message.system("You are a billing assistant."),
            Message.user(
                "Is invoice 42 paid?", data=[DataBlock(id="d1", content="Invoice 42: open", source="crm")]
            ),
            Message.assistant(tool_calls=[ToolCall(id="call_1", name="lookup", arguments={"id": 42})]),
            Message.tool("call_1", '{"status": "paid"}', name="lookup"),
        ],
        tools=[ToolSpec(name="lookup", description="Find an invoice", parameters={"type": "object"})],
        max_tokens=200,
        temperature=0.2,
        stop=["END"],
        seed=7,
    )
    await provider.complete(MODEL, request)
    body = server.body
    assert body["messages"][0] == {"role": "system", "content": "You are a billing assistant."}
    assert body["messages"][1]["role"] == "user"
    assert body["messages"][1]["content"].startswith('Is invoice 42 paid?\n\n<data id="d1" source="crm"')
    assert body["messages"][2] == {
        "role": "assistant",
        "content": None,
        "tool_calls": [
            {"id": "call_1", "type": "function", "function": {"name": "lookup", "arguments": '{"id": 42}'}}
        ],
    }
    assert body["messages"][3] == {"role": "tool", "tool_call_id": "call_1", "content": '{"status": "paid"}'}
    assert body["tools"] == [
        {
            "type": "function",
            "function": {
                "name": "lookup",
                "description": "Find an invoice",
                "parameters": {"type": "object"},
            },
        }
    ]
    assert "tool_choice" not in body
    assert (body["max_tokens"], body["temperature"], body["stop"], body["seed"]) == (200, 0.2, ["END"], 7)


@pytest.mark.parametrize(
    ("choice", "sent"),
    [
        ("required", "required"),
        ("none", "none"),
        ("lookup", {"type": "function", "function": {"name": "lookup"}}),
    ],
)
async def test_tool_choice_is_translated(choice: str, sent: Any) -> None:
    server = Server()
    request = ASK.model_copy(update={"tools": [ToolSpec(name="lookup")], "tool_choice": choice})
    await provider_for(server).complete(MODEL, request)
    assert server.body["tool_choice"] == sent


async def test_the_output_limit_uses_the_name_the_server_wants() -> None:
    server = Server()
    capped = MODEL.model_copy(update={"max_output_tokens": 4_096})
    await provider_for(server).complete(capped, ASK)
    assert server.body["max_tokens"] == 4_096
    await provider_for(server, max_tokens_param="max_completion_tokens").complete(
        capped, ASK.model_copy(update={"max_tokens": 100})
    )
    assert server.body["max_completion_tokens"] == 100
    assert "max_tokens" not in server.body
    await provider_for(server).complete(capped, ASK.model_copy(update={"max_tokens": 50_000}))
    assert server.body["max_tokens"] == 4_096, "never more than the model can write"
    await provider_for(server).complete(MODEL, ASK)
    assert "max_tokens" not in server.body, "without a limit the server's default applies"


async def test_a_schema_is_requested_in_the_way_the_server_supports() -> None:
    request = ModelRequest(
        messages=[Message.system("Classify tickets."), Message.user("My invoice is wrong")],
        response_schema=LABEL,
    )
    server = Server()
    await provider_for(server, strict_schema=True).complete(MODEL, request)
    assert server.body["response_format"] == {
        "type": "json_schema",
        "json_schema": {"name": "response", "schema": LABEL, "strict": True},
    }
    assert len(server.body["messages"]) == 2

    await provider_for(server, structured_output="json_object").complete(MODEL, request)
    assert server.body["response_format"] == {"type": "json_object"}
    system = server.body["messages"][0]
    assert system["content"].startswith("Classify tickets.\n\nReply with a single JSON value")
    assert json.dumps(LABEL, sort_keys=True) in system["content"]
    assert len(server.body["messages"]) == 2

    await provider_for(server, structured_output="prompt").complete(
        MODEL, ASK.model_copy(update={"response_schema": LABEL})
    )
    assert "response_format" not in server.body
    assert [message["role"] for message in server.body["messages"]] == ["system", "user"]


async def test_a_models_extra_body_is_merged_into_the_request() -> None:
    server = Server()
    model = MODEL.model_copy(update={"options": {"extra_body": {"top_k": 20, "reasoning_effort": "low"}}})
    await provider_for(server).complete(model, ASK)
    assert (server.body["top_k"], server.body["reasoning_effort"]) == (20, "low")


async def test_a_models_reasoning_effort_is_sent() -> None:
    server = Server()
    await provider_for(server).complete(
        MODEL.model_copy(update={"options": {"reasoning_effort": "high"}}), ASK
    )
    assert server.body["reasoning_effort"] == "high"
    await provider_for(server).complete(MODEL, ASK)
    assert "reasoning_effort" not in server.body


async def test_the_key_can_come_from_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    server = Server()
    provider = provider_for(server, api_key_env="HG_TEST_PROVIDER_KEY")
    monkeypatch.delenv("HG_TEST_PROVIDER_KEY", raising=False)
    with pytest.raises(ProviderAccessError, match="HG_TEST_PROVIDER_KEY is not set"):
        await provider.complete(MODEL, ASK)
    monkeypatch.setenv("HG_TEST_PROVIDER_KEY", "from-env")
    await provider.complete(MODEL, ASK)
    assert server.requests[-1].headers["authorization"] == "Bearer from-env"
    await provider_for(server).complete(MODEL, ASK)
    assert "authorization" not in server.requests[-1].headers
    with pytest.raises(ConfigurationError, match="base_url"):
        OpenAICompatibleProvider("x", base_url="")


# -- answers -----------------------------------------------------------------------------------


async def test_tool_calls_come_back_as_tool_calls() -> None:
    calls = [
        {"id": "call_a", "type": "function", "function": {"name": "lookup", "arguments": '{"id": 42}'}},
        {"type": "function", "function": {"name": "note", "arguments": "not json"}},
        {"id": "call_c", "type": "function", "function": {"name": "ping", "arguments": ""}},
    ]
    server = Server(
        completion(None, tool_calls=calls, finish_reason="tool_calls"), completion(None, tool_calls=calls[:1])
    )
    provider = provider_for(server)
    response = await provider.complete(MODEL, ASK)
    assert response.content == ""
    assert response.finish_reason == "tool_calls"
    assert response.tool_calls == [
        ToolCall(id="call_a", name="lookup", arguments={"id": 42}),
        ToolCall(id="call_1", name="note", arguments={"_unparsed": "not json"}),
        ToolCall(id="call_c", name="ping", arguments={}),
    ]
    # a server that reports "stop" together with tool calls is corrected
    assert (await provider.complete(MODEL, ASK)).finish_reason == "tool_calls"


@pytest.mark.parametrize(
    ("reported", "expected"),
    [
        ("stop", "stop"),
        ("length", "length"),
        ("content_filter", "content_filter"),
        ("function_call", "tool_calls"),
        ("odd", "stop"),
    ],
)
async def test_finish_reasons_are_translated(reported: str, expected: str) -> None:
    server = Server(completion(finish_reason=reported))
    assert (await provider_for(server).complete(MODEL, ASK)).finish_reason == expected


async def test_cached_tokens_and_content_parts_are_understood() -> None:
    usage = {
        "prompt_tokens": 1_000,
        "completion_tokens": 50,
        "prompt_tokens_details": {"cached_tokens": 800, "cache_write_tokens": 100},
    }
    parts = completion(usage=usage)
    parts["choices"][0]["message"]["content"] = [
        {"type": "text", "text": "Yes, "},
        {"type": "text", "text": "paid."},
    ]
    response = await provider_for(Server(parts)).complete(MODEL, ASK)
    assert response.content == "Yes, paid."
    assert response.usage == TokenUsage(
        input_tokens=1_000, output_tokens=50, cache_read_tokens=800, cache_write_tokens=100
    )
    silent = completion()
    del silent["usage"]
    assert (await provider_for(Server(silent)).complete(MODEL, ASK)).usage == TokenUsage()


# -- failures ----------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("answer", "error", "text"),
    [
        (
            httpx.Response(429, json={"error": {"message": "slow down"}}, headers={"retry-after": "7"}),
            RateLimitedError,
            "answered 429: slow down",
        ),
        (httpx.Response(401, json={"error": {"message": "bad key"}}), ProviderAccessError, "bad key"),
        (httpx.Response(402, json={"error": "out of credit"}), ProviderAccessError, "out of credit"),
        (httpx.Response(403, text="forbidden"), ProviderAccessError, "forbidden"),
        (
            httpx.Response(400, json={"error": {"code": "context_length_exceeded"}}),
            PermanentError,
            "context_length_exceeded",
        ),
        (httpx.Response(404, json={"detail": "no such model"}), PermanentError, "no such model"),
        (httpx.Response(408, text=""), TransientError, "answered 408"),
        (httpx.Response(500, text="oops"), TransientError, "oops"),
        (httpx.Response(503, json={"error": {"message": "overloaded"}}), TransientError, "overloaded"),
        (httpx.ReadTimeout("slow"), TimeoutError, "did not answer in time"),
        (httpx.ConnectError("refused"), TransientError, "is unreachable: ConnectError"),
        (httpx.Response(200, text="<html>"), TransientError, "not JSON"),
        (httpx.Response(200, json={"choices": []}), TransientError, "no choices"),
    ],
)
async def test_failures_are_reported_in_the_terms_the_router_understands(
    answer: httpx.Response | Exception, error: type[Exception], text: str
) -> None:
    provider = provider_for(Server(answer))
    with pytest.raises(error, match=text) as raised:
        await provider.complete(MODEL, ASK)
    if isinstance(raised.value, RateLimitedError):
        assert raised.value.retry_after == 7
        assert raised.value.resource == "local"
    if error is PermanentError:
        assert not isinstance(raised.value, ProviderAccessError)


async def test_a_rate_limit_without_a_usable_hint_has_no_retry_after() -> None:
    answer = httpx.Response(429, text="", headers={"retry-after": "Wed, 21 Oct 2026 07:28:00 GMT"})
    with pytest.raises(RateLimitedError) as raised:
        await provider_for(Server(answer)).complete(MODEL, ASK)
    assert raised.value.retry_after is None


# -- streaming ---------------------------------------------------------------------------------


async def test_a_stream_yields_text_as_it_arrives_and_assembles_the_response() -> None:
    server = Server(
        sse(
            {"choices": [{"delta": {"role": "assistant", "content": ""}}]},
            {"choices": [{"delta": {"content": "Yes, "}}]},
            {"choices": [{"delta": {"content": "on Monday."}, "finish_reason": None}]},
            {"choices": [{"delta": {}, "finish_reason": "stop"}]},
            {"choices": [], "usage": {"prompt_tokens": 12, "completion_tokens": 5}},
            "[DONE]",
        )
    )
    provider = provider_for(server)
    deltas = [delta async for delta in provider.stream(MODEL, ASK)]
    assert [delta.content for delta in deltas] == ["Yes, ", "on Monday.", ""]
    final = deltas[-1]
    assert final.done
    assert final.response is not None
    assert final.response.content == "Yes, on Monday."
    assert final.response.usage == TokenUsage(input_tokens=12, output_tokens=5)
    assert final.response.finish_reason == "stop"
    assert server.body["stream"] is True
    assert server.body["stream_options"] == {"include_usage": True}

    quiet = Server(sse({"choices": [{"delta": {"content": "ok"}}]}, "[DONE]"))
    _ = [delta async for delta in provider_for(quiet, stream_usage=False).stream(MODEL, ASK)]
    assert "stream_options" not in quiet.body


async def test_streamed_tool_calls_are_put_together_from_their_fragments() -> None:
    server = Server(
        sse(
            {
                "choices": [
                    {
                        "delta": {
                            "tool_calls": [
                                {"index": 0, "id": "call_a", "function": {"name": "lookup", "arguments": ""}}
                            ]
                        }
                    }
                ]
            },
            {"choices": [{"delta": {"tool_calls": [{"index": 0, "function": {"arguments": '{"id":'}}]}}]},
            {
                "choices": [
                    {
                        "delta": {
                            "tool_calls": [
                                {"index": 1, "id": "call_b", "function": {"name": "note", "arguments": "{}"}}
                            ]
                        }
                    }
                ]
            },
            {"choices": [{"delta": {"tool_calls": [{"index": 0, "function": {"arguments": " 42}"}}]}}]},
            "not json, ignored",
            {"choices": [{"delta": {}, "finish_reason": "tool_calls"}]},
        )
    )
    deltas = [delta async for delta in provider_for(server).stream(MODEL, ASK)]
    assert len(deltas) == 1
    final = deltas[0].response
    assert final is not None
    assert final.finish_reason == "tool_calls"
    assert final.tool_calls == [
        ToolCall(id="call_a", name="lookup", arguments={"id": 42}),
        ToolCall(id="call_b", name="note", arguments={}),
    ]
    assert deltas[0].tool_calls == final.tool_calls


class InParts(httpx.AsyncByteStream):
    """A body that arrives a few bytes at a time, cut anywhere."""

    def __init__(self, body: bytes, size: int) -> None:
        self.body, self.size = body, size

    async def __aiter__(self) -> AsyncIterator[bytes]:
        for start in range(0, len(self.body), self.size):
            yield self.body[start : start + self.size]


@pytest.mark.parametrize("line_end", ["\n", "\r\n", "\r"], ids=["lf", "crlf", "cr"])
@pytest.mark.parametrize("size", [1, 7, 10_000])
async def test_characters_that_look_like_line_ends_do_not_cut_a_piece_in_two(
    line_end: str, size: int
) -> None:
    """JSON allows U+2028, U+2029 and U+0085 in a string. The piece that held one was lost without a word."""
    pieces = ["Terms:\u2028", "30 days\u2029net\u0085", " \N{EURO SIGN}40 \N{WHITE HEAVY CHECK MARK}"]
    events = [json.dumps(text_piece(text), ensure_ascii=False) for text in pieces]
    events += [json.dumps({"choices": [{"delta": {}, "finish_reason": "stop"}]}), "[DONE]"]
    body = "".join(f": keep-alive{line_end * 2}data: {event}{line_end * 2}" for event in events)
    got, response = await streamed(httpx.Response(200, stream=InParts(body.encode(), size)))
    assert got == pieces
    assert response.content == "".join(pieces)


async def test_the_halves_of_an_emoji_in_two_pieces_become_one() -> None:
    halves = sse(
        text_piece("Paid \ud83d"), text_piece("\udc4d."), text_piece(" \ud83d", finish_reason="stop")
    )
    got, response = await streamed(halves)
    assert got == ["Paid ", "\N{THUMBS UP SIGN}.", " ", "\ufffd"]
    assert response.content == "Paid \N{THUMBS UP SIGN}. \ufffd"
    answer = httpx.Response(200, content=json.dumps(completion("Paid \ud83d")).encode())
    whole = await provider_for(Server(answer)).complete(MODEL, ASK)
    assert whole.content == "Paid \ufffd"


async def test_a_stream_that_stops_half_way_is_not_a_whole_answer() -> None:
    cut = Server(sse(text_piece("The invoice is ")))
    seen: list[str] = []
    with pytest.raises(TransientError, match="closed the stream before the answer was complete"):
        async for delta in provider_for(cut).stream(MODEL, ASK):
            seen.append(delta.content)
    assert seen == ["The invoice is "]
    with pytest.raises(TransientError, match="closed the stream"):
        await streamed(httpx.Response(200, content=b""))
    # Either sign of the end is enough: not every server sends both.
    assert (await streamed(sse(text_piece("Paid.", finish_reason="stop"))))[1].content == "Paid."
    assert (await streamed(sse(text_piece("Paid."), "[DONE]")))[1].finish_reason == "stop"


BOTH = [
    ToolCall(id="a", name="lookup", arguments={"id": 1}),
    ToolCall(id="b", name="lookup", arguments={"id": 2}),
]


@pytest.mark.parametrize("index", [{"index": 0}, {"index": None}, {}], ids=["zero", "null", "missing"])
async def test_parallel_calls_that_share_an_index_stay_apart(index: dict[str, Any]) -> None:
    """Gemini streams its parallel calls this way. They were merged into one call that no tool understood."""
    _, response = await streamed(
        sse(
            call_piece(**index, id="a", function={"name": "lookup", "arguments": '{"id": 1}'}),
            call_piece(**index, id="b", function={"name": "lookup", "arguments": '{"id": 2}'}),
            call_piece("tool_calls", **index, id="c", function={"name": "today", "arguments": "{}"}),
        )
    )
    assert response.tool_calls == [*BOTH, ToolCall(id="c", name="today", arguments={})]

    no_ids = [
        call_piece(**index, id="", function={"name": "lookup", "arguments": '{"id": 1}'}),
        call_piece("tool_calls", **index, function={"name": "note", "arguments": '{"id": 2}'}),
    ]
    _, response = await streamed(sse(*no_ids))
    assert [(call.id, call.name, call.arguments) for call in response.tool_calls] == [
        ("call_0", "lookup", {"id": 1}),
        ("call_1", "note", {"id": 2}),
    ]


async def test_a_call_whose_name_or_id_changes_from_fragment_to_fragment_is_still_one_call() -> None:
    repeated = sse(
        call_piece(index=0, id="a", function={"name": "lookup", "arguments": ""}),
        call_piece(index=0, id="other", function={"name": "lookup", "arguments": '{"id"'}),
        call_piece(index=0, id="another", function={"name": "lookup", "arguments": ": 1}"}),
        call_piece(index=1, id="b", function={"name": "lookup", "arguments": '{"id": 2'}),
        call_piece(index=1, id="b", function={"name": "lookup", "arguments": "}"}),
        call_piece("tool_calls", index=1, id="b", function={"name": "lookup", "arguments": ""}),
    )
    assert (await streamed(repeated))[1].tool_calls == BOTH
    in_pieces = sse(
        call_piece(index=0, id="a", function={"name": "look"}),
        call_piece(index=0, function={"name": "up", "arguments": '{"id": 1}'}),
        call_piece("tool_calls", index=0, function={"arguments": None}),
    )
    assert (await streamed(in_pieces))[1].tool_calls == BOTH[:1]


async def test_the_tool_calls_of_an_answer_that_was_cut_off_are_not_passed_on() -> None:
    """Half of the arguments can look like all of them."""
    calls = [
        {"id": "a", "type": "function", "function": {"name": "lookup", "arguments": '{"id": 1}'}},
        {"id": "b", "type": "function", "function": {"name": "refund", "arguments": '{"amount": 1'}},
    ]
    cut = completion("Let me see.", tool_calls=calls, finish_reason="length")
    whole = await provider_for(Server(cut)).complete(MODEL, ASK)
    _, in_pieces = await streamed(
        sse(
            text_piece("Let me see."),
            *(call_piece(index=number, **call) for number, call in enumerate(calls)),
            {"choices": [{"delta": {}, "finish_reason": "length"}]},
        )
    )
    for response in (whole, in_pieces):
        assert (response.content, response.tool_calls) == ("Let me see.", [])
        assert (response.finish_reason, response.native) == ("length", None)


async def test_a_refusal_is_a_refusal_and_not_an_empty_answer() -> None:
    """OpenAI declines a structured request in a field of its own, with the content left empty."""
    declined = completion(None)
    declined["choices"][0]["message"]["refusal"] = "I cannot help with that."
    whole = await provider_for(Server(declined)).complete(MODEL, ASK)
    pieces, in_pieces = await streamed(
        sse(
            {"choices": [{"delta": {"role": "assistant", "content": None, "refusal": ""}}]},
            {"choices": [{"delta": {"refusal": "I cannot "}}]},
            {"choices": [{"delta": {"refusal": "help with that."}, "finish_reason": "stop"}]},
        )
    )
    assert pieces == ["I cannot ", "help with that."]
    for response in (whole, in_pieces):
        assert response.finish_reason == "content_filter"
        assert response.content == "I cannot help with that."


SIGNED = {"google": {"thought_signature": "sig-A"}}


async def test_fields_a_server_adds_to_tool_calls_go_back_to_the_same_model_only() -> None:
    """Gemini signs its tool calls and refuses the next turn if the signature is missing."""
    calls = [
        {
            "id": "call_a",
            "type": "function",
            "function": {"name": "lookup", "arguments": '{"id": 42}'},
            "extra_content": SIGNED,
        },
        {"id": "call_b", "type": "function", "function": {"name": "note", "arguments": "{}"}},
    ]
    server = Server(completion(None, tool_calls=calls, finish_reason="tool_calls"))
    provider = provider_for(server)
    first = await provider.complete(MODEL, ASK)
    assert first.native == {
        "format": "openai.chat",
        "provider": "local",
        "model": "org/small-chat-v1",
        "tool_calls": {"call_a": {"extra_content": SIGNED}},
    }

    follow_up = ModelRequest(
        messages=[
            *ASK.messages,
            first.to_message(),
            Message.tool("call_a", '{"status": "paid"}'),
            Message.tool("call_b", "noted"),
        ]
    )
    await provider.complete(MODEL, follow_up)
    sent = server.body["messages"][1]["tool_calls"]
    assert sent[0] == {
        "extra_content": SIGNED,
        "id": "call_a",
        "type": "function",
        "function": {"name": "lookup", "arguments": '{"id": 42}'},
    }
    assert "extra_content" not in sent[1]

    # Another model, or another provider, gets the calls without what this one added.
    other_model = ModelSpec(id="big", provider="local", api_model="org/big-chat-v1")
    await provider.complete(other_model, follow_up)
    assert all("extra_content" not in call for call in server.body["messages"][1]["tool_calls"])
    other_server = Server()
    other = OpenAICompatibleProvider(
        "elsewhere",
        base_url="http://other.test/v1",
        client=httpx.AsyncClient(transport=httpx.MockTransport(other_server)),
    )
    await other.complete(MODEL, follow_up)
    assert all("extra_content" not in call for call in other_server.body["messages"][1]["tool_calls"])

    # An answer whose calls carry nothing extra has no native turn.
    plain = Server(completion(None, tool_calls=calls[1:], finish_reason="tool_calls"))
    assert (await provider_for(plain).complete(MODEL, ASK)).native is None


async def test_fields_a_server_adds_to_streamed_tool_calls_are_kept() -> None:
    server = Server(
        sse(
            {
                "choices": [
                    {
                        "delta": {
                            "tool_calls": [
                                {
                                    "index": 0,
                                    "id": "call_a",
                                    "type": "function",
                                    "function": {"name": "lookup", "arguments": '{"id": 42}'},
                                    "extra_content": SIGNED,
                                }
                            ]
                        }
                    }
                ]
            },
            {"choices": [{"delta": {}, "finish_reason": "tool_calls"}]},
        ),
        completion(),
    )
    provider = provider_for(server)
    deltas = [delta async for delta in provider.stream(MODEL, ASK)]
    final = deltas[-1].response
    assert final is not None
    assert final.native == {
        "format": "openai.chat",
        "provider": "local",
        "model": "org/small-chat-v1",
        "tool_calls": {"call_a": {"extra_content": SIGNED}},
    }
    await provider.complete(
        MODEL, ModelRequest(messages=[*ASK.messages, final.to_message(), Message.tool("call_a", "paid")])
    )
    assert server.body["messages"][1]["tool_calls"][0]["extra_content"] == SIGNED


async def test_a_stream_reports_failures_before_and_during_the_answer() -> None:
    refused = Server(
        httpx.Response(429, json={"error": {"message": "slow down"}}, headers={"retry-after": "3"})
    )
    with pytest.raises(RateLimitedError) as limited:
        _ = [delta async for delta in provider_for(refused).stream(MODEL, ASK)]
    assert limited.value.retry_after == 3

    broken = Server(sse({"choices": [{"delta": {"content": "Yes"}}]}, {"error": {"message": "worker died"}}))
    seen: list[str] = []
    with pytest.raises(TransientError, match="failed during the stream: worker died"):
        async for delta in provider_for(broken).stream(MODEL, ASK):
            seen.append(delta.content)
    assert seen == ["Yes"]

    with pytest.raises(TimeoutError):
        _ = [delta async for delta in provider_for(Server(httpx.ReadTimeout("slow"))).stream(MODEL, ASK)]
    with pytest.raises(TransientError, match="unreachable"):
        _ = [delta async for delta in provider_for(Server(httpx.ConnectError("no"))).stream(MODEL, ASK)]


# -- embeddings and health ---------------------------------------------------------------------

EMBED = ModelSpec(id="embed", provider="local", api_model="org/embed-v1", kind="embedding", dimensions=3)


async def test_embeddings_come_back_in_the_order_of_the_inputs() -> None:
    answer = {
        "data": [{"index": 1, "embedding": [0, 1, 0]}, {"index": 0, "embedding": [1, 0, 0]}],
        "usage": {"prompt_tokens": 9, "total_tokens": 9},
    }
    server = Server(answer, answer)
    provider = provider_for(server)
    response = await provider.embed(EMBED, EmbeddingRequest(inputs=["first", "second"], dimensions=3))
    assert response.vectors == [[1.0, 0.0, 0.0], [0.0, 1.0, 0.0]]
    assert response.usage.input_tokens == 9
    assert (response.model, response.provider) == ("embed", "local")
    assert str(server.requests[0].url) == "http://models.test/v1/embeddings"
    assert server.body == {"model": "org/embed-v1", "input": ["first", "second"]}

    shortened = EMBED.model_copy(update={"options": {"send_dimensions": True}})
    await provider.embed(shortened, EmbeddingRequest(inputs=["first", "second"]))
    assert server.body["dimensions"] == 3

    with pytest.raises(TransientError, match="no embeddings"):
        await provider_for(Server({"object": "list"})).embed(EMBED, EmbeddingRequest(inputs=["x"]))


async def test_health_asks_for_the_model_list() -> None:
    server = Server(
        httpx.Response(200, json={"data": []}), httpx.Response(503, text="down"), httpx.ConnectError("no")
    )
    provider = provider_for(server, api_key="k")
    await provider.health()
    assert (server.requests[0].method, str(server.requests[0].url)) == ("GET", "http://models.test/v1/models")
    assert server.requests[0].headers["authorization"] == "Bearer k"
    with pytest.raises(TransientError):
        await provider.health()
    with pytest.raises(TransientError, match="unreachable"):
        await provider.health()
    await provider.aclose()


async def test_the_adapter_owns_and_closes_the_client_it_creates() -> None:
    provider = OpenAICompatibleProvider("local", base_url="http://models.test/v1")
    await provider.aclose()
    assert provider._client.is_closed
    shared = httpx.AsyncClient(transport=httpx.MockTransport(Server()))
    await OpenAICompatibleProvider("local", base_url="http://models.test/v1", client=shared).aclose()
    assert not shared.is_closed
    await shared.aclose()


# -- through the router ------------------------------------------------------------------------


async def test_the_router_prices_falls_back_and_cools_down_on_what_the_adapter_reports() -> None:
    primary = Server(
        httpx.Response(429, json={"error": {"message": "slow down"}}, headers={"retry-after": "20"}),
        completion("from the primary"),
    )
    secondary = Server(completion('{"label": "billing"}'))
    catalog = ModelCatalog(
        [
            ModelSpec(id="small", provider="one", price={"input": 1.0, "output": 2.0}, quality=0.9),  # type: ignore[arg-type]
            ModelSpec(id="other", provider="two", price={"input": 3.0, "output": 6.0}, quality=0.5),  # type: ignore[arg-type]
        ]
    )
    providers = {
        "one": OpenAICompatibleProvider(
            "one",
            base_url="http://one.test/v1",
            client=httpx.AsyncClient(transport=httpx.MockTransport(primary)),
        ),
        "two": OpenAICompatibleProvider(
            "two",
            base_url="http://two.test/v1",
            client=httpx.AsyncClient(transport=httpx.MockTransport(secondary)),
        ),
    }
    router = Router(catalog, providers)
    request = ASK.model_copy(update={"response_schema": LABEL})
    response = await router.complete(request, scope=Scope.system("tenant-a"))
    assert response.model == "other"
    assert response.parsed == {"label": "billing"}
    assert [(a.model, a.outcome) for a in response.route.attempts] == [
        ("small", "rate_limited"),
        ("other", "ok"),
    ]
    assert response.cost_usd == pytest.approx((12 * 3.0 + 5 * 6.0) / 1_000_000)
    assert router.stats()["small"].cooldown_seconds == pytest.approx(20, abs=1)
    assert secondary.body["response_format"]["type"] == "json_schema"
    await router.aclose()
