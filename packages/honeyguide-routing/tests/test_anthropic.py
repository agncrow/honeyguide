"""The Claude adapter, driven through the real SDK against a mocked HTTP transport.

Nothing here reaches the network: the SDK's HTTP client is given a transport that plays
back recorded-style event streams. What these tests establish is that the adapter sends
the request the API documents and reads the documented answer. They do not replace a run
against the live API.
"""

from __future__ import annotations

import json
from typing import Any

import pytest

from honeyguide.core.errors import ConfigurationError, PermanentError, RateLimitedError, TransientError
from honeyguide.core.llm import (
    DataBlock,
    EmbeddingRequest,
    Message,
    ModelRequest,
    TokenUsage,
    ToolCall,
    ToolSpec,
)
from honeyguide.core.scope import Scope
from honeyguide.routing import (
    ModelCatalog,
    ModelSpec,
    Pricing,
    ProviderAccessError,
    Router,
    RoutingPolicy,
    TaskPolicy,
)

anthropic = pytest.importorskip("anthropic")
httpx2 = pytest.importorskip("httpx2")

from honeyguide.routing import AnthropicProvider  # noqa: E402

MODEL = ModelSpec(id="opus", provider="anthropic", api_model="claude-opus-5-5", forced_tool_choice=False)
ASK = ModelRequest(messages=[Message.user("Is the invoice paid?")])
LABEL = {"type": "object", "properties": {"label": {"type": "string"}}, "required": ["label"]}


def events(
    blocks: list[dict[str, Any]],
    *,
    stop_reason: str = "end_turn",
    usage: dict[str, int] | None = None,
    output_tokens: int = 12,
    final_usage: dict[str, Any] | None = None,
    model: str = "claude-opus-5-5",
) -> bytes:
    """A Messages API event stream that ends in a message with these content blocks."""
    start_usage = {"input_tokens": 25, "output_tokens": 1, **(usage or {})}
    out: list[tuple[str, dict[str, Any]]] = [
        (
            "message_start",
            {
                "type": "message_start",
                "message": {
                    "id": "msg_01",
                    "type": "message",
                    "role": "assistant",
                    "model": model,
                    "content": [],
                    "stop_reason": None,
                    "stop_sequence": None,
                    "usage": start_usage,
                },
            },
        )
    ]
    for index, block in enumerate(blocks):
        kind = block["type"]
        if kind == "text":
            start: dict[str, Any] = {"type": "text", "text": ""}
            text = block["text"]
            half = max(1, len(text) // 2)
            deltas = [{"type": "text_delta", "text": part} for part in (text[:half], text[half:]) if part]
        elif kind == "tool_use":
            start = {"type": "tool_use", "id": block["id"], "name": block["name"], "input": {}}
            raw = block.get("partial_json", json.dumps(block["input"]))
            deltas = [{"type": "input_json_delta", "partial_json": raw}]
        elif kind == "thinking":
            start = {"type": "thinking", "thinking": "", "signature": ""}
            deltas = [
                {"type": "thinking_delta", "thinking": block["thinking"]},
                {"type": "signature_delta", "signature": block["signature"]},
            ]
        else:
            start, deltas = dict(block), []
        out.append(
            ("content_block_start", {"type": "content_block_start", "index": index, "content_block": start})
        )
        out.extend(
            ("content_block_delta", {"type": "content_block_delta", "index": index, "delta": delta})
            for delta in deltas
        )
        out.append(("content_block_stop", {"type": "content_block_stop", "index": index}))
    out.append(
        (
            "message_delta",
            {
                "type": "message_delta",
                "delta": {"stop_reason": stop_reason, "stop_sequence": None},
                "usage": final_usage or {"output_tokens": output_tokens},
            },
        )
    )
    out.append(("message_stop", {"type": "message_stop"}))
    return "".join(f"event: {name}\ndata: {json.dumps(data)}\n\n" for name, data in out).encode()


def stream_response(body: bytes) -> Any:
    return httpx2.Response(200, content=body, headers={"content-type": "text/event-stream"})


def error_response(status: int, kind: str, message: str, headers: dict[str, str] | None = None) -> Any:
    return httpx2.Response(
        status, json={"type": "error", "error": {"type": kind, "message": message}}, headers=headers or {}
    )


class Api:
    """Plays back queued answers and keeps the requests the SDK made."""

    def __init__(self, *answers: Any) -> None:
        self.answers = list(answers)
        self.requests: list[Any] = []

    def __call__(self, request: Any) -> Any:
        self.requests.append(request)
        answer = (
            self.answers.pop(0) if self.answers else events([{"type": "text", "text": "Yes, on Monday."}])
        )
        if isinstance(answer, Exception):
            raise answer
        return stream_response(answer) if isinstance(answer, bytes) else answer

    @property
    def body(self) -> dict[str, Any]:
        return json.loads(self.requests[-1].content)  # type: ignore[no-any-return]


def provider_for(api: Api, **settings: Any) -> AnthropicProvider:
    client = anthropic.AsyncAnthropic(
        api_key="test-key",
        max_retries=0,
        http_client=anthropic.DefaultAsyncHttpxClient(transport=httpx2.MockTransport(api)),
    )
    return AnthropicProvider(client=client, **settings)


# -- requests ----------------------------------------------------------------------------------


async def test_a_plain_request_is_streamed_to_the_messages_api() -> None:
    api = Api()
    provider = provider_for(api)
    response = await provider.complete(MODEL, ASK)

    sent = api.requests[0]
    assert sent.url.path == "/v1/messages"
    assert "test-key" in (sent.headers.get("x-api-key") or sent.headers.get("authorization", ""))
    assert sent.headers["anthropic-version"]
    assert api.body == {
        "model": "claude-opus-5-5",
        "max_tokens": 16_000,
        "messages": [{"role": "user", "content": "Is the invoice paid?"}],
        "cache_control": {"type": "ephemeral"},
        "stream": True,
    }
    assert response.content == "Yes, on Monday."
    assert response.finish_reason == "stop"
    assert response.usage == TokenUsage(input_tokens=25, output_tokens=12)
    assert (response.model, response.provider) == ("opus", "anthropic")
    assert response.native is None
    assert response.cost_usd == 0


async def test_sampling_parameters_are_never_sent() -> None:
    api = Api()
    request = ASK.model_copy(update={"temperature": 0.2, "seed": 7, "stop": ["END"], "max_tokens": 300})
    await provider_for(api).complete(MODEL, request)
    body = api.body
    assert "temperature" not in body
    assert "seed" not in body
    assert "top_p" not in body
    assert body["stop_sequences"] == ["END"]
    assert body["max_tokens"] == 300


async def test_the_output_limit_comes_from_the_request_the_model_or_the_default() -> None:
    api = Api()
    provider = provider_for(api, default_max_tokens=2_000)
    await provider.complete(MODEL, ASK)
    assert api.body["max_tokens"] == 2_000
    capped = MODEL.model_copy(update={"max_output_tokens": 8_000})
    await provider.complete(capped, ASK)
    assert api.body["max_tokens"] == 8_000
    await provider.complete(capped.model_copy(update={"options": {"max_tokens": 1_000}}), ASK)
    assert api.body["max_tokens"] == 1_000
    await provider.complete(capped, ASK.model_copy(update={"max_tokens": 50_000}))
    assert api.body["max_tokens"] == 8_000, "never more than the model can write"


async def test_a_conversation_with_tools_is_translated() -> None:
    api = Api()
    request = ModelRequest(
        messages=[
            Message.system("You are a billing assistant."),
            Message.system("Answer briefly."),
            Message.user(
                "Are invoices 42 and 43 paid?", data=[DataBlock(id="d1", content="ACME", source="crm")]
            ),
            Message.assistant(
                "Let me check.",
                tool_calls=[
                    ToolCall(id="toolu_1", name="lookup", arguments={"id": 42}),
                    ToolCall(id="toolu_2", name="lookup", arguments={"id": 43}),
                ],
            ),
            Message.tool("toolu_1", '{"status": "paid"}'),
            Message.tool("toolu_2", ""),
            Message.user("And invoice 44?"),
        ],
        tools=[ToolSpec(name="lookup", description="Find an invoice", parameters={"type": "object"})],
    )
    await provider_for(api, strict_tools=True, eager_tool_input=True).complete(MODEL, request)
    body = api.body
    assert body["system"] == "You are a billing assistant.\n\nAnswer briefly."
    assert [message["role"] for message in body["messages"]] == ["user", "assistant", "user", "user"]
    assert body["messages"][0]["content"].startswith(
        'Are invoices 42 and 43 paid?\n\n<data id="d1" source="crm"'
    )
    assert body["messages"][1]["content"] == [
        {"type": "text", "text": "Let me check."},
        {"type": "tool_use", "id": "toolu_1", "name": "lookup", "input": {"id": 42}},
        {"type": "tool_use", "id": "toolu_2", "name": "lookup", "input": {"id": 43}},
    ]
    # the results of parallel tool calls travel in one user turn
    assert body["messages"][2]["content"] == [
        {"type": "tool_result", "tool_use_id": "toolu_1", "content": '{"status": "paid"}'},
        {"type": "tool_result", "tool_use_id": "toolu_2", "content": "(no content)"},
    ]
    assert body["messages"][3] == {"role": "user", "content": "And invoice 44?"}
    assert body["tools"] == [
        {
            "name": "lookup",
            "description": "Find an invoice",
            "input_schema": {"type": "object"},
            "strict": True,
            "eager_input_streaming": True,
        }
    ]
    assert "tool_choice" not in body


@pytest.mark.parametrize(
    ("choice", "sent"),
    [
        ("none", {"type": "none"}),
        ("required", {"type": "any"}),
        ("lookup", {"type": "tool", "name": "lookup"}),
    ],
)
async def test_tool_choice_is_translated(choice: str, sent: dict[str, str]) -> None:
    api = Api()
    request = ASK.model_copy(update={"tools": [ToolSpec(name="lookup")], "tool_choice": choice})
    await provider_for(api).complete(MODEL, request)
    assert api.body["tool_choice"] == sent
    assert "eager_input_streaming" not in api.body["tools"][0], "off for a client that was passed in"
    assert "strict" not in api.body["tools"][0]


async def test_eager_tool_input_can_be_turned_off_for_one_model() -> None:
    api = Api()
    provider = provider_for(api, eager_tool_input=True)
    request = ASK.model_copy(update={"tools": [ToolSpec(name="lookup")]})
    await provider.complete(MODEL, request)
    assert api.body["tools"][0]["eager_input_streaming"] is True
    await provider.complete(MODEL.model_copy(update={"options": {"eager_tool_input": False}}), request)
    assert "eager_input_streaming" not in api.body["tools"][0]


async def test_a_schema_becomes_a_structured_output_format() -> None:
    api = Api(events([{"type": "text", "text": '{"label": "billing"}'}]))
    response = await provider_for(api).complete(MODEL, ASK.model_copy(update={"response_schema": LABEL}))
    fmt = api.body["output_config"]["format"]
    assert fmt["type"] == "json_schema"
    assert fmt["schema"]["properties"] == {"label": {"type": "string"}}
    assert fmt["schema"]["additionalProperties"] is False
    assert LABEL.get("additionalProperties") is None, "the caller's schema is not changed"
    assert response.content == '{"label": "billing"}'
    assert response.parsed is None, "checking the answer against the schema is the router's job"


async def test_model_options_reach_the_api() -> None:
    api = Api()
    model = MODEL.model_copy(
        update={
            "options": {
                "effort": "low",
                "thinking": {"type": "adaptive", "display": "summarized"},
                "inference_geo": "eu",
                "prompt_caching": False,
            }
        }
    )
    await provider_for(api).complete(model, ASK.model_copy(update={"response_schema": LABEL}))
    body = api.body
    assert body["output_config"]["effort"] == "low"
    assert body["output_config"]["format"]["type"] == "json_schema"
    assert body["thinking"] == {"type": "adaptive", "display": "summarized"}
    assert body["inference_geo"] == "eu"
    assert "cache_control" not in body

    await provider_for(api, prompt_caching=False).complete(MODEL, ASK)
    assert "cache_control" not in api.body


async def test_refusal_fallbacks_use_the_beta_endpoint_only_when_asked_for() -> None:
    api = Api()
    provider = provider_for(api)
    await provider.complete(MODEL, ASK)
    assert "anthropic-beta" not in api.requests[-1].headers
    assert "fallbacks" not in api.body

    await provider.complete(MODEL.model_copy(update={"options": {"refusal_fallbacks": "default"}}), ASK)
    assert api.requests[-1].headers["anthropic-beta"] == "server-side-fallback-2026-07-01"
    assert api.body["fallbacks"] == "default"
    assert api.requests[-1].url.path == "/v1/messages"

    named = MODEL.model_copy(update={"options": {"refusal_fallbacks": ["claude-opus-4-8"]}})
    await provider.complete(named, ASK)
    assert api.body["fallbacks"] == [{"model": "claude-opus-4-8"}]


# -- answers -----------------------------------------------------------------------------------


async def test_tool_calls_come_back_as_tool_calls() -> None:
    api = Api(
        events(
            [
                {"type": "text", "text": "Checking."},
                {"type": "tool_use", "id": "toolu_1", "name": "lookup", "input": {"id": 42}},
                {"type": "tool_use", "id": "toolu_2", "name": "note", "input": {}},
            ],
            stop_reason="tool_use",
        )
    )
    response = await provider_for(api).complete(
        MODEL, ASK.model_copy(update={"tools": [ToolSpec(name="lookup")]})
    )
    assert response.content == "Checking."
    assert response.finish_reason == "tool_calls"
    assert response.tool_calls == [
        ToolCall(id="toolu_1", name="lookup", arguments={"id": 42}),
        ToolCall(id="toolu_2", name="note", arguments={}),
    ]
    assert response.native is None


async def test_cached_tokens_are_part_of_the_input_count() -> None:
    usage = {"input_tokens": 40, "cache_read_input_tokens": 900, "cache_creation_input_tokens": 60}
    api = Api(events([{"type": "text", "text": "ok"}], usage=usage, output_tokens=7))
    response = await provider_for(api).complete(MODEL, ASK)
    assert response.usage == TokenUsage(
        input_tokens=1_000, output_tokens=7, cache_read_tokens=900, cache_write_tokens=60
    )
    price = Pricing(input=4.0, output=20.0, cache_read=0.2, cache_write=5.0)
    assert price.cost(response.usage) == pytest.approx(
        (40 * 4.0 + 900 * 0.2 + 60 * 5.0 + 7 * 20.0) / 1_000_000
    )


@pytest.mark.parametrize(
    ("reason", "finish"),
    [
        ("end_turn", "stop"),
        ("stop_sequence", "stop"),
        ("pause_turn", "stop"),
        ("max_tokens", "length"),
        ("model_context_window_exceeded", "length"),
    ],
)
async def test_stop_reasons_are_translated(reason: str, finish: str) -> None:
    api = Api(events([{"type": "text", "text": "partial"}], stop_reason=reason))
    assert (await provider_for(api).complete(MODEL, ASK)).finish_reason == finish


async def test_a_declined_request_has_no_content() -> None:
    api = Api(events([{"type": "text", "text": "I can't"}], stop_reason="refusal"))
    response = await provider_for(api).complete(MODEL, ASK)
    assert response.finish_reason == "content_filter"
    assert response.content == ""
    assert response.tool_calls == []
    assert response.usage.input_tokens == 25


async def test_a_cut_off_answer_passes_on_no_tool_calls() -> None:
    cut = events(
        [
            {"type": "text", "text": "Updating both."},
            {
                "type": "tool_use",
                "id": "toolu_1",
                "name": "update",
                "input": {},
                "partial_json": '{"ids": [1, 2',
            },
        ],
        stop_reason="max_tokens",
    )
    response = await provider_for(Api(cut)).complete(
        MODEL, ASK.model_copy(update={"tools": [ToolSpec(name="update")]})
    )
    assert response.finish_reason == "length"
    assert response.content == "Updating both."
    assert response.tool_calls == []
    assert response.native is None


async def test_reasoning_blocks_are_kept_and_replayed_unchanged() -> None:
    thinking = {"type": "thinking", "thinking": "The CRM has it.", "signature": "sig-abc"}
    first = events(
        [
            thinking,
            {"type": "text", "text": "Checking."},
            {"type": "tool_use", "id": "toolu_1", "name": "lookup", "input": {"id": 42}},
        ],
        stop_reason="tool_use",
    )
    api = Api(first)
    provider = provider_for(api)
    tools = [ToolSpec(name="lookup")]
    response = await provider.complete(MODEL, ASK.model_copy(update={"tools": tools}))
    assert response.native == {
        "format": "anthropic.messages",
        "model": "claude-opus-5-5",
        "content": [
            thinking,
            {"type": "text", "text": "Checking."},
            {"type": "tool_use", "id": "toolu_1", "name": "lookup", "input": {"id": 42}},
        ],
    }

    follow_up = ModelRequest(
        messages=[ASK.messages[0], response.to_message(), Message.tool("toolu_1", "paid")], tools=tools
    )
    await provider.complete(MODEL, follow_up)
    assert api.body["messages"][1] == {"role": "assistant", "content": response.native["content"]}

    # an assistant turn written by another provider is sent as text and tool calls
    foreign = response.to_message().model_copy(
        update={"native": {"format": "someone.else", "content": [{"x": 1}]}}
    )
    await provider.complete(
        MODEL,
        follow_up.model_copy(
            update={"messages": [ASK.messages[0], foreign, Message.tool("toolu_1", "paid")]}
        ),
    )
    assert api.body["messages"][1]["content"] == [
        {"type": "text", "text": "Checking."},
        {"type": "tool_use", "id": "toolu_1", "name": "lookup", "input": {"id": 42}},
    ]


async def test_a_rejected_replay_is_sent_once_more_without_the_reasoning_blocks() -> None:
    native = {
        "format": "anthropic.messages",
        "model": "claude-opus-5-5",
        "content": [
            {"type": "thinking", "thinking": "", "signature": "old"},
            {"type": "text", "text": "Checking."},
        ],
    }
    history = [
        ASK.messages[0],
        Message(role="assistant", content="Checking.", native=native),
        Message.user("Go on."),
    ]
    request = ModelRequest(messages=history)
    api = Api(error_response(400, "invalid_request_error", "thinking block cannot be used here"))
    response = await provider_for(api).complete(MODEL, request)
    assert response.content == "Yes, on Monday."
    assert len(api.requests) == 2
    assert json.loads(api.requests[0].content)["messages"][1]["content"] == native["content"]
    assert json.loads(api.requests[1].content)["messages"][1]["content"] == [
        {"type": "text", "text": "Checking."}
    ]

    # a request with nothing to drop is not sent twice
    api = Api(error_response(400, "invalid_request_error", "max_tokens is too large"))
    with pytest.raises(PermanentError, match="max_tokens is too large"):
        await provider_for(api).complete(MODEL, ASK)
    assert len(api.requests) == 1


async def test_after_a_server_side_fallback_only_the_last_models_tool_calls_count(
    caplog: pytest.LogCaptureFixture,
) -> None:
    switch = {
        "type": "fallback",
        "from": {"model": "claude-opus-5-5"},
        "to": {"model": "claude-opus-4-8"},
        "trigger": {"type": "refusal", "category": "cyber"},
    }
    blocks = [
        {"type": "text", "text": "Looking at "},
        {"type": "tool_use", "id": "toolu_old", "name": "lookup", "input": {"id": 1}},
        switch,
        {"type": "text", "text": "the invoice."},
        {"type": "tool_use", "id": "toolu_new", "name": "lookup", "input": {"id": 2}},
    ]
    attempts = [
        {"type": "message", "model": "claude-opus-5-5", "input_tokens": 500, "output_tokens": 30,
         "cache_creation_input_tokens": 0, "cache_read_input_tokens": 0},
        {"type": "fallback_message", "model": "claude-opus-4-8", "input_tokens": 80, "output_tokens": 40,
         "cache_creation_input_tokens": 20, "cache_read_input_tokens": 400},
    ]  # fmt: skip
    body = events(blocks, stop_reason="tool_use", final_usage={"output_tokens": 40, "iterations": attempts})
    api = Api(body)
    model = MODEL.model_copy(update={"options": {"refusal_fallbacks": "default"}})
    request = ASK.model_copy(update={"tools": [ToolSpec(name="lookup")]})
    with caplog.at_level("INFO", logger="honeyguide.routing"):
        response = await provider_for(api).complete(model, request)

    # the tool call the first model made before it declined is not run
    assert [call.id for call in response.tool_calls] == ["toolu_new"]
    # the second model continued from the text the first one had written
    assert response.content == "Looking at the invoice."
    assert response.native is None
    assert response.model == "opus", "the answer is recorded under the model that was routed to"
    assert "claude-opus-5-5 declined and claude-opus-4-8 answered" in caplog.text
    # both attempts are counted
    assert response.usage == TokenUsage(
        input_tokens=500 + 80 + 20 + 400, output_tokens=70, cache_read_tokens=400, cache_write_tokens=20
    )


# -- failures ----------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("answer", "error", "text"),
    [
        (
            error_response(429, "rate_limit_error", "slow down", {"retry-after": "7"}),
            RateLimitedError,
            "slow down",
        ),
        (
            error_response(401, "authentication_error", "invalid x-api-key"),
            ProviderAccessError,
            "invalid x-api-key",
        ),
        (error_response(403, "permission_error", "not allowed"), ProviderAccessError, "not allowed"),
        (error_response(402, "billing_error", "no credit"), ProviderAccessError, "no credit"),
        (
            error_response(400, "invalid_request_error", "prompt is too long"),
            PermanentError,
            "prompt is too long",
        ),
        (error_response(404, "not_found_error", "model: nope"), PermanentError, "model: nope"),
        (error_response(413, "request_too_large", "too large"), PermanentError, "too large"),
        (error_response(500, "api_error", "internal"), TransientError, "internal"),
        (error_response(529, "overloaded_error", "overloaded"), TransientError, "overloaded"),
        (error_response(504, "timeout_error", "took too long"), TransientError, "took too long"),
    ],
)
async def test_api_errors_are_reported_in_the_terms_the_router_understands(
    answer: Any, error: type[Exception], text: str
) -> None:
    with pytest.raises(error, match=text) as raised:
        await provider_for(Api(answer)).complete(MODEL, ASK)
    if isinstance(raised.value, RateLimitedError):
        assert raised.value.retry_after == 7
        assert raised.value.resource == "anthropic"
    if error is PermanentError:
        assert not isinstance(raised.value, ProviderAccessError)


async def test_connection_problems_are_transient_and_timeouts_are_timeouts() -> None:
    with pytest.raises(TimeoutError, match="did not answer in time"):
        await provider_for(Api(httpx2.ReadTimeout("slow"))).complete(MODEL, ASK)
    with pytest.raises(TransientError, match="unreachable"):
        await provider_for(Api(httpx2.ConnectError("refused"))).complete(MODEL, ASK)


async def test_an_error_inside_the_stream_is_classified_by_its_type() -> None:
    body = (
        events([{"type": "text", "text": "Yes"}]).split(b"event: message_delta")[0]
        + b'event: error\ndata: {"type": "error", "error": {"type": "overloaded_error", "message": "Overloaded"}}\n\n'
    )
    with pytest.raises(TransientError, match="Overloaded"):
        await provider_for(Api(body)).complete(MODEL, ASK)


# -- streaming, embeddings, health, catalog entries ---------------------------------------------


async def test_a_stream_yields_text_and_ends_with_the_whole_response() -> None:
    api = Api(
        events(
            [
                {"type": "text", "text": "Checking now."},
                {"type": "tool_use", "id": "toolu_1", "name": "lookup", "input": {"id": 42}},
            ],
            stop_reason="tool_use",
        )
    )
    deltas = [delta async for delta in provider_for(api).stream(MODEL, ASK)]
    assert [delta.content for delta in deltas[:-1]] == ["Checki", "ng now."]
    final = deltas[-1]
    assert final.done
    assert final.response is not None
    assert final.response.content == "Checking now."
    assert final.tool_calls == [ToolCall(id="toolu_1", name="lookup", arguments={"id": 42})]
    assert final.response.finish_reason == "tool_calls"

    with pytest.raises(RateLimitedError):
        _ = [
            delta
            async for delta in provider_for(Api(error_response(429, "rate_limit_error", "slow down"))).stream(
                MODEL, ASK
            )
        ]


async def test_there_are_no_embeddings() -> None:
    with pytest.raises(PermanentError, match="no embeddings endpoint"):
        await provider_for(Api()).embed(MODEL, EmbeddingRequest(inputs=["x"]))


async def test_health_lists_one_model() -> None:
    listing = httpx2.Response(200, json={"data": [], "has_more": False, "first_id": None, "last_id": None})
    api = Api(listing, error_response(401, "authentication_error", "invalid x-api-key"))
    provider = provider_for(api)
    await provider.health()
    assert api.requests[0].url.path == "/v1/models"
    assert api.requests[0].url.params["limit"] == "1"
    with pytest.raises(ProviderAccessError):
        await provider.health()
    await provider.aclose()


async def test_a_catalog_entry_can_be_built_from_the_models_api() -> None:
    info = {
        "id": "claude-opus-5-5",
        "type": "model",
        "display_name": "Claude Opus 5.5",
        "created_at": "2026-01-01T00:00:00Z",
        "max_input_tokens": 1_000_000,
        "max_tokens": 128_000,
        "capabilities": {
            "image_input": {"supported": True},
            "structured_outputs": {"supported": True},
            "pdf_input": {"supported": True},
        },
    }
    api = Api(httpx2.Response(200, json=info), httpx2.Response(200, json={**info, "capabilities": None}))
    provider = provider_for(api)
    price = Pricing(input=4.0, output=20.0, cache_read=0.2)
    spec = await provider.model_spec("claude-opus-5-5", price=price, id="opus", regions=("us",), tier=3)
    assert api.requests[0].url.path == "/v1/models/claude-opus-5-5"
    assert (spec.id, spec.api_model, spec.provider) == ("opus", "claude-opus-5-5", "anthropic")
    assert (spec.context_tokens, spec.max_output_tokens) == (1_000_000, 128_000)
    assert spec.vision
    assert spec.json_output
    assert spec.forced_tool_choice is False
    assert (spec.regions, spec.tier, spec.price) == (("us",), 3, price)

    bare = await provider.model_spec("claude-opus-5-5", price=price)
    assert bare.id == "claude-opus-5-5"
    assert not bare.vision
    assert not bare.json_output


def test_the_adapter_builds_its_own_client_with_retries_off() -> None:
    provider = AnthropicProvider("claude", api_key="test-key", base_url="http://localhost:9", timeout=30)
    assert provider.name == "claude"
    assert provider._client.max_retries == 0
    assert provider._eager_tool_input is True
    assert str(provider._client.base_url).startswith("http://localhost:9")


# -- through the router ------------------------------------------------------------------------


# -- cloud platforms -----------------------------------------------------------------------------


def mocked(api: Api) -> Any:
    return anthropic.DefaultAsyncHttpxClient(transport=httpx2.MockTransport(api))


TOOLS = ModelRequest(
    messages=[Message.user("Is the invoice paid?")],
    tools=[ToolSpec(name="lookup", description="Find an invoice.", parameters={"type": "object"})],
)


async def test_claude_in_amazon_bedrock_takes_the_messages_api_with_its_model_names() -> None:
    api = Api()
    client = anthropic.AsyncAnthropicBedrockMantle(
        aws_region="us-east-1", api_key="bedrock-key", max_retries=0, http_client=mocked(api)
    )
    provider = AnthropicProvider("bedrock", client=client)
    assert provider.platform == "bedrock"
    model = MODEL.model_copy(update={"api_model": "anthropic.claude-opus-5-5"})

    response = await provider.complete(model, TOOLS)
    assert response.content == "Yes, on Monday."
    (request,) = api.requests
    assert str(request.url) == "https://bedrock-mantle.us-east-1.api.aws/anthropic/v1/messages"
    assert api.body["model"] == "anthropic.claude-opus-5-5"
    assert api.body["cache_control"] == {"type": "ephemeral"}, "automatic caching works there"
    assert "eager_input_streaming" not in api.body["tools"][0], "off unless asked for on a cloud platform"
    asked = AnthropicProvider("bedrock", client=client, eager_tool_input=True)
    await asked.complete(model, TOOLS)
    assert api.body["tools"][0]["eager_input_streaming"] is True


async def test_vertex_names_the_model_in_the_address() -> None:
    api = Api()
    client = anthropic.AsyncAnthropicVertex(
        region="global",
        project_id="acme-ai",
        access_token="google-token",
        max_retries=0,
        http_client=mocked(api),
    )
    provider = AnthropicProvider("vertex", client=client)
    assert provider.platform == "vertex"

    response = await provider.complete(MODEL, ASK)
    assert response.content == "Yes, on Monday."
    (request,) = api.requests
    assert request.url.path == (
        "/v1/projects/acme-ai/locations/global/publishers/anthropic/models/claude-opus-5-5:streamRawPredict"
    )
    assert request.headers["authorization"] == "Bearer google-token"
    assert "model" not in api.body and api.body["anthropic_version"]
    assert api.body["cache_control"] == {"type": "ephemeral"}


async def test_bedrock_invoke_model_marks_the_end_of_the_conversation_for_caching() -> None:
    api = Api(httpx2.Response(400, json={"message": "stop here"}))
    client = anthropic.AsyncAnthropicBedrock(
        aws_region="us-west-2", api_key="bedrock-key", max_retries=0, http_client=mocked(api)
    )
    provider = AnthropicProvider("bedrock", client=client)
    assert provider.platform == "bedrock-runtime"
    model = MODEL.model_copy(update={"api_model": "global.anthropic.claude-opus-5-5"})
    conversation = ModelRequest(
        messages=[
            Message.system("You check invoices."),
            Message.user("Is the invoice paid?"),
            Message.assistant("", tool_calls=[ToolCall(id="toolu_1", name="lookup", arguments={})]),
            Message.tool("toolu_1", "paid on Monday"),
        ]
    )

    with pytest.raises(PermanentError, match="400"):
        await provider.complete(model, conversation)
    (request,) = api.requests
    assert request.url.path == "/model/global.anthropic.claude-opus-5-5/invoke-with-response-stream"
    assert "cache_control" not in api.body, "that endpoint does not take automatic caching"
    last = api.body["messages"][-1]["content"][-1]
    assert (last["type"], last["cache_control"]) == ("tool_result", {"type": "ephemeral"})
    assert all("cache_control" not in block for block in api.body["messages"][1]["content"])

    api.answers.append(httpx2.Response(400, json={"message": "stop here"}))
    with pytest.raises(PermanentError):
        await provider.complete(model, ASK)
    assert api.body["messages"] == [
        {
            "role": "user",
            "content": [
                {"type": "text", "text": "Is the invoice paid?", "cache_control": {"type": "ephemeral"}}
            ],
        }
    ]


def test_the_cache_mark_goes_on_a_copy_and_skips_reasoning() -> None:
    from honeyguide.routing.providers.anthropic import _mark_for_caching

    kept = [{"type": "text", "text": "Checking."}, {"type": "thinking", "thinking": "Hm.", "signature": "s"}]
    messages: list[dict[str, Any]] = [{"role": "assistant", "content": kept}]
    _mark_for_caching(messages)
    assert messages[0]["content"][0]["cache_control"] == {"type": "ephemeral"}
    assert "cache_control" not in messages[0]["content"][1]
    assert kept == [
        {"type": "text", "text": "Checking."},
        {"type": "thinking", "thinking": "Hm.", "signature": "s"},
    ]


async def test_what_a_cloud_platform_lacks_is_refused_or_skipped() -> None:
    api = Api()
    client = anthropic.AsyncAnthropicBedrockMantle(
        aws_region="us-east-1", api_key="bedrock-key", max_retries=0, http_client=mocked(api)
    )
    provider = AnthropicProvider("bedrock", client=client)
    fallbacks = MODEL.model_copy(update={"options": {"refusal_fallbacks": "default"}})
    with pytest.raises(ConfigurationError, match='on_refusal = "fallback"'):
        await provider.complete(fallbacks, ASK)
    geo = MODEL.model_copy(update={"options": {"inference_geo": "us"}})
    with pytest.raises(ConfigurationError, match="inference_geo needs the Claude API"):
        await provider.complete(geo, ASK)
    assert await provider.health() is None
    with pytest.raises(ConfigurationError, match="no Models API"):
        await provider.model_spec("anthropic.claude-opus-5-5", price=Pricing(input=4, output=20))
    assert api.requests == [], "nothing was sent"


async def test_a_package_the_platform_needs_is_named_when_it_is_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import importlib.util

    if importlib.util.find_spec("botocore") is not None:
        pytest.skip("botocore is installed, so AWS requests can be signed")
    monkeypatch.delenv("AWS_BEARER_TOKEN_BEDROCK", raising=False)
    monkeypatch.delenv("ANTHROPIC_AWS_API_KEY", raising=False)
    api = Api()
    client = anthropic.AsyncAnthropicBedrockMantle(
        aws_region="us-east-1", max_retries=0, http_client=mocked(api)
    )
    provider = AnthropicProvider("bedrock", client=client)
    with pytest.raises(
        ConfigurationError, match=r"Claude in Amazon Bedrock: .*botocore.*honeyguide-routing\[bedrock\]"
    ):
        await provider.complete(MODEL, ASK)
    with pytest.raises(ConfigurationError, match="botocore"):
        async for _ in provider.stream(MODEL, ASK):
            pass
    assert api.requests == []


def test_the_adapter_builds_the_client_of_each_platform(monkeypatch: pytest.MonkeyPatch) -> None:
    bedrock = AnthropicProvider("bedrock", platform="bedrock", region="eu-west-1", api_key="bedrock-key")
    assert isinstance(bedrock._client, anthropic.AsyncAnthropicBedrockMantle)
    assert str(bedrock._client.base_url) == "https://bedrock-mantle.eu-west-1.api.aws/anthropic/"
    runtime = AnthropicProvider("runtime", platform="bedrock-runtime", region="us-west-2")
    assert isinstance(runtime._client, anthropic.AsyncAnthropicBedrock)
    assert runtime.platform == "bedrock-runtime"
    vertex = AnthropicProvider("vertex", platform="vertex", region="us", project_id="acme-ai")
    assert isinstance(vertex._client, anthropic.AsyncAnthropicVertex)
    assert vertex._client.region == "us"
    assert vertex._client.max_retries == 0, "the router decides what to try next"

    monkeypatch.delenv("CLOUD_ML_REGION", raising=False)
    with pytest.raises(ConfigurationError, match="Claude on Vertex AI: No region was given"):
        AnthropicProvider("vertex", platform="vertex", project_id="acme-ai")
    with pytest.raises(ConfigurationError, match="Google credentials, not an API key"):
        AnthropicProvider("vertex", platform="vertex", region="global", api_key="key")
    with pytest.raises(ConfigurationError, match="project_id is for Vertex AI"):
        AnthropicProvider("bedrock", platform="bedrock", region="us-east-1", project_id="acme-ai")
    with pytest.raises(ConfigurationError, match="platform must be one of"):
        AnthropicProvider("azure", platform="azure")  # type: ignore[arg-type]
    with pytest.raises(ConfigurationError, match="region and project_id are for Bedrock and Vertex"):
        AnthropicProvider("claude", region="us-east-1")
    with pytest.raises(ConfigurationError, match="used only when the adapter builds the client"):
        AnthropicProvider("claude", client=anthropic.AsyncAnthropic(api_key="k"), region="us-east-1")


def test_a_configuration_file_names_the_platform() -> None:
    from honeyguide.routing import gateway_from_config

    router = gateway_from_config(
        {
            "providers": {"bedrock": {"type": "anthropic", "platform": "bedrock", "region": "us-east-2"}},
            "models": [{"id": "opus", "provider": "bedrock", "api_model": "anthropic.claude-opus-5-5"}],
        },
        env={},
    )
    assert isinstance(router, Router)
    provider = router.providers["bedrock"]
    assert isinstance(provider, AnthropicProvider)
    assert provider.platform == "bedrock"


async def test_the_router_prices_a_claude_answer_and_falls_back_on_a_refusal() -> None:
    api = Api(
        events([{"type": "text", "text": "no"}], stop_reason="refusal"),
        events(
            [{"type": "text", "text": '{"label": "billing"}'}], usage={"input_tokens": 100}, output_tokens=10
        ),
    )
    catalog = ModelCatalog(
        [
            ModelSpec(
                id="opus",
                provider="anthropic",
                api_model="claude-opus-5-5",
                price=Pricing(input=4.0, output=20.0, cache_read=0.2),
                quality=0.9,
                forced_tool_choice=False,
            ),
            ModelSpec(
                id="haiku",
                provider="anthropic",
                api_model="claude-haiku-5-5",
                price=Pricing(input=0.1, output=0.5),
                quality=0.3,
                forced_tool_choice=False,
            ),
        ]
    )
    policy = RoutingPolicy(default=TaskPolicy(on_refusal="fallback"))
    router = Router(catalog, [provider_for(api)], policy=policy)
    request = ASK.model_copy(update={"response_schema": LABEL})
    response = await router.complete(request, scope=Scope.system("tenant-a"))
    assert [(a.model, a.outcome) for a in response.route.attempts] == [("opus", "refused"), ("haiku", "ok")]
    assert response.parsed == {"label": "billing"}
    assert json.loads(api.requests[1].content)["model"] == "claude-haiku-5-5"
    refused_cost = (25 * 4.0 + 12 * 20.0) / 1_000_000
    answered_cost = (100 * 0.1 + 10 * 0.5) / 1_000_000
    assert response.cost_usd == pytest.approx(refused_cost + answered_cost)

    # a request that forces a tool call is not sent to models that reject that
    with pytest.raises(Exception, match="cannot be forced to call a tool"):
        await router.complete(
            ASK.model_copy(update={"tools": [ToolSpec(name="lookup")], "tool_choice": "required"}),
            scope=Scope.system("tenant-a"),
        )
