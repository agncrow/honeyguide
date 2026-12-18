"""The scripted provider that tests and examples use."""

from __future__ import annotations

import asyncio

import pytest

from honeyguide.core.clock import FakeClock
from honeyguide.core.errors import PermanentError, RateLimitedError, TransientError
from honeyguide.core.llm import EmbeddingRequest, Message, ModelRequest, ModelResponse, TokenUsage, ToolCall
from honeyguide.routing import BaseProvider, MockProvider, ModelSpec, Provider

SMALL = ModelSpec(id="small", provider="mock")
LARGE = ModelSpec(id="large", provider="mock")
ASK = ModelRequest(messages=[Message.user("Is the invoice paid?")])


async def test_an_unscripted_model_names_itself_and_estimates_tokens() -> None:
    provider = MockProvider()
    response = await provider.complete(SMALL, ASK)
    assert response.content == "small: Is the invoice paid?"
    assert (response.model, response.provider) == ("small", "mock")
    assert response.usage == TokenUsage(input_tokens=9, output_tokens=7)
    assert response.finish_reason == "stop"
    assert isinstance(provider, Provider)


async def test_an_unscripted_structured_request_gets_the_smallest_fitting_value() -> None:
    schema = {
        "type": "object",
        "required": ["label", "score", "tags", "owner", "kind"],
        "properties": {
            "label": {"type": "string", "minLength": 2},
            "score": {"type": "integer", "minimum": 3},
            "tags": {"type": "array", "items": {"type": "string"}, "minItems": 1},
            "owner": {"$ref": "#/$defs/owner"},
            "kind": {"enum": ["bug", "question"]},
            "optional": {"type": "boolean"},
        },
        "$defs": {
            "owner": {"type": "object", "required": ["active"], "properties": {"active": {"type": "boolean"}}}
        },
    }
    response = await MockProvider().complete(
        SMALL, ModelRequest(messages=[Message.user("x")], response_schema=schema)
    )
    assert (
        response.content
        == '{"kind": "bug", "label": "xx", "owner": {"active": false}, "score": 3, "tags": [""]}'
    )
    assert response.parsed is None


async def test_queued_replies_are_used_in_order_before_the_responder() -> None:
    provider = MockProvider()
    provider.on("small", lambda request, model: f"{model.id} says {len(request.messages)}")
    provider.reply(
        "small", "first", {"label": "second"}, ModelResponse(content="third", finish_reason="length")
    )
    answers = [await provider.complete(SMALL, ASK) for _ in range(4)]
    assert [answer.content for answer in answers] == ["first", '{"label": "second"}', "third", "small says 1"]
    assert answers[2].finish_reason == "length"
    assert (await provider.complete(LARGE, ASK)).content.startswith("large:")


async def test_a_default_responder_and_async_responders_work() -> None:
    async def slow(request: ModelRequest, model: ModelSpec) -> str:
        await asyncio.sleep(0)
        return "from a coroutine"

    provider = MockProvider(respond=lambda request, model: "by default")
    provider.on("large", slow)
    assert (await provider.complete(SMALL, ASK)).content == "by default"
    assert (await provider.complete(LARGE, ASK)).content == "from a coroutine"


async def test_a_reply_with_tool_calls_finishes_with_tool_calls() -> None:
    provider = MockProvider()
    provider.reply(
        "small", ModelResponse(tool_calls=[ToolCall(id="c1", name="lookup", arguments={"id": "42"})])
    )
    response = await provider.complete(SMALL, ASK)
    assert response.finish_reason == "tool_calls"
    assert response.usage.output_tokens > 0


async def test_scripted_usage_is_kept() -> None:
    provider = MockProvider()
    provider.reply(
        "small", ModelResponse(content="ok", usage=TokenUsage(input_tokens=1_000, output_tokens=50))
    )
    assert (await provider.complete(SMALL, ASK)).usage == TokenUsage(input_tokens=1_000, output_tokens=50)


async def test_failures_can_be_scripted_for_a_number_of_calls() -> None:
    provider = MockProvider()
    provider.fail("small", TransientError("down"), times=2)
    provider.fail("small", lambda: RateLimitedError(retry_after=5))
    for expected in (TransientError, TransientError, RateLimitedError):
        with pytest.raises(expected):
            await provider.complete(SMALL, ASK)
    assert (await provider.complete(SMALL, ASK)).content
    assert provider.calls_to("small") == 4


async def test_a_failure_can_last_until_the_model_recovers() -> None:
    provider = MockProvider()
    provider.fail("small", PermanentError("no"), times=None)
    for _ in range(3):
        with pytest.raises(PermanentError):
            await provider.complete(SMALL, ASK)
    provider.recover("small")
    assert (await provider.complete(SMALL, ASK)).content
    provider.fail("small", PermanentError("no"), times=None)
    provider.fail("large", PermanentError("no"), times=None)
    provider.recover()
    assert (await provider.complete(SMALL, ASK)).content
    assert (await provider.complete(LARGE, ASK)).content


async def test_latency_passes_on_the_clock() -> None:
    clock = FakeClock()
    provider = MockProvider(clock=clock, latency_ms=100)
    provider.latency("large", 800)
    start = clock.now()
    await provider.complete(SMALL, ASK)
    assert clock.now() - start == pytest.approx(0.1)
    await provider.complete(LARGE, ASK)
    assert clock.now() - start == pytest.approx(0.9)


async def test_a_call_can_take_as_long_as_the_catalog_says() -> None:
    clock = FakeClock()
    provider = MockProvider(clock=clock, latency_ms=100, catalog_latency=True)
    slow = SMALL.model_copy(update={"latency_ms": 400.0})
    start = clock.now()
    await provider.complete(slow, ASK)
    assert clock.now() - start == pytest.approx(0.4)
    # an entry without a figure takes the default, and a scripted latency wins over both
    await provider.complete(LARGE, ASK)
    assert clock.now() - start == pytest.approx(0.5)
    provider.latency("small", 50)
    await provider.complete(slow, ASK)
    assert clock.now() - start == pytest.approx(0.55)


async def test_a_held_model_waits_until_it_is_released() -> None:
    provider = MockProvider()
    provider.hold("small")
    call = asyncio.ensure_future(provider.complete(SMALL, ASK))
    for _ in range(5):
        await asyncio.sleep(0)
    assert not call.done()
    assert (await provider.complete(LARGE, ASK)).content
    provider.release("small")
    assert (await call).content == "small: Is the invoice paid?"
    provider.hold("small")
    provider.hold("large")
    provider.release()
    assert (await provider.complete(SMALL, ASK)).content


async def test_a_stream_delivers_the_answer_in_pieces_and_then_the_whole() -> None:
    provider = MockProvider(chunk_chars=10)
    provider.reply("small", "The invoice was paid on Monday.")
    deltas = [delta async for delta in provider.stream(SMALL, ASK)]
    assert [delta.content for delta in deltas[:-1]] == ["The invoic", "e was paid", " on Monday", "."]
    last = deltas[-1]
    assert last.done
    assert last.response is not None
    assert last.response.content == "The invoice was paid on Monday."
    assert provider.calls[-1].kind == "stream"


async def test_a_stream_can_fail_before_or_in_the_middle() -> None:
    provider = MockProvider(chunk_chars=5)
    provider.fail("small", TransientError("refused"))
    with pytest.raises(TransientError):
        _ = [delta async for delta in provider.stream(SMALL, ASK)]

    provider.reply("small", "0123456789abcdef")
    provider.interrupt_stream("small", after_chunks=2, error=TransientError("cut"))
    seen: list[str] = []
    with pytest.raises(TransientError, match="cut"):
        async for delta in provider.stream(SMALL, ASK):
            seen.append(delta.content)
    assert seen == ["01234", "56789"]
    assert [delta.content async for delta in provider.stream(SMALL, ASK)][-1] == ""


async def test_embeddings_are_deterministic_unit_vectors_per_vector_space() -> None:
    provider = MockProvider()
    model = ModelSpec(id="embed", provider="mock", kind="embedding", dimensions=12)
    twin = ModelSpec(id="embed-eu", provider="mock", kind="embedding", dimensions=12, vector_space="embed")
    other = ModelSpec(id="other", provider="mock", kind="embedding", dimensions=12)
    request = EmbeddingRequest(inputs=["refund policy", "weather"])
    first = await provider.embed(model, request)
    assert len(first.vectors) == 2
    assert all(len(vector) == 12 for vector in first.vectors)
    assert sum(value * value for value in first.vectors[0]) == pytest.approx(1.0)
    assert first.vectors[0] != first.vectors[1]
    assert (await provider.embed(model, request)).vectors == first.vectors
    assert (await provider.embed(twin, request)).vectors == first.vectors
    assert (await provider.embed(other, request)).vectors != first.vectors
    assert first.usage.input_tokens == 6
    assert (first.model, first.provider) == ("embed", "mock")
    assert provider.calls[-1].kind == "embed"
    assert provider.calls[-1].request is None


async def test_health_reports_what_the_test_chose() -> None:
    provider = MockProvider()
    await provider.health()
    provider.set_healthy(False)
    with pytest.raises(ConnectionError):
        await provider.health()
    provider.recover()
    await provider.health()
    await provider.aclose()


async def test_the_base_provider_streams_by_completing_and_refuses_embeddings() -> None:
    class Echo(BaseProvider):
        name = "echo"

        async def complete(self, model: ModelSpec, request: ModelRequest) -> ModelResponse:
            return ModelResponse(content=request.messages[-1].content)

    provider = Echo()
    deltas = [delta async for delta in provider.stream(SMALL, ASK)]
    assert [delta.content for delta in deltas] == ["Is the invoice paid?", ""]
    assert deltas[-1].done
    with pytest.raises(PermanentError, match="does not serve embeddings"):
        await provider.embed(SMALL, EmbeddingRequest(inputs=["x"]))
    await provider.health()
    await provider.aclose()
    with pytest.raises(NotImplementedError):
        await BaseProvider().complete(SMALL, ASK)
