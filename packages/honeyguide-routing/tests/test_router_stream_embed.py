"""Streaming and embeddings through the router."""

from __future__ import annotations

from typing import Any

import pytest

from honeyguide.context import GatewayEmbedder
from honeyguide.core.breaker import BreakerConfig, BreakerState
from honeyguide.core.clock import FakeClock
from honeyguide.core.errors import BudgetExceededError, PermanentError, TransientError
from honeyguide.core.llm import (
    EmbeddingRequest,
    EmbeddingResponse,
    Message,
    ModelDelta,
    ModelRequest,
    ModelResponse,
    TokenUsage,
)
from honeyguide.core.scope import Scope
from honeyguide.routing import (
    AllModelsFailedError,
    BaseProvider,
    CallOverBudgetError,
    HedgePolicy,
    InvalidOutputError,
    MockProvider,
    ModelCatalog,
    ModelSpec,
    ModelsUnavailableError,
    NoRouteError,
    Pricing,
    Router,
    RoutingPolicy,
    SpendLimit,
    StreamInterruptedError,
    TaskPolicy,
    TenantPolicy,
)
from honeyguide.routing.testing import mock_router

SCOPE = Scope.system("tenant-a")
SMALL = {"id": "small", "price": {"input": 1.0, "output": 2.0}, "quality": 0.7}
LARGE = {"id": "large", "price": {"input": 10.0, "output": 20.0}, "quality": 0.9}
LABEL = {"type": "object", "properties": {"label": {"type": "string"}}, "required": ["label"]}


def ask(text: str = "Is the invoice paid?", **fields: Any) -> ModelRequest:
    return ModelRequest(messages=[Message.user(text)], **fields)


async def collect(
    router: Router, request: ModelRequest, scope: Scope = SCOPE
) -> tuple[list[str], ModelResponse]:
    pieces: list[str] = []
    final: ModelResponse | None = None
    async for delta in router.stream(request, scope=scope):
        if delta.done:
            final = delta.response
        else:
            pieces.append(delta.content)
    assert final is not None
    return pieces, final


# -- streaming ---------------------------------------------------------------------------------


async def test_a_stream_delivers_pieces_and_ends_with_the_routed_response() -> None:
    router, provider = mock_router([SMALL, LARGE])
    provider.reply("small", "The invoice was paid on Monday morning.")
    provider.latency("small", 300)
    pieces, final = await collect(router, ask())
    assert pieces == ["The invoice was ", "paid on Monday m", "orning."]
    assert final.content == "".join(pieces)
    assert (final.model, final.provider) == ("small", "mock")
    assert final.cost_usd == pytest.approx((9 * 1.0 + 10 * 2.0) / 1_000_000)
    assert final.latency_ms == pytest.approx(300)
    assert [(a.model, a.outcome) for a in final.route.attempts] == [("small", "ok")]
    assert final.route.candidates == ["small", "large"]
    assert provider.calls[0].kind == "stream"
    assert (await router.spend("tenant-a"))["small"].calls == 1


async def test_a_stream_falls_back_until_the_first_piece_has_arrived() -> None:
    router, provider = mock_router([SMALL, LARGE])
    provider.fail("small", TransientError("refused"))
    pieces, final = await collect(router, ask())
    assert final.model == "large"
    assert "".join(pieces) == "large: Is the invoice paid?"
    assert [(a.model, a.outcome) for a in final.route.attempts] == [("small", "error"), ("large", "ok")]


async def test_a_stream_that_breaks_in_the_middle_is_not_restarted_on_another_model() -> None:
    router, provider = mock_router([SMALL, LARGE])
    provider.reply("small", "0123456789abcdef0123456789abcdef0123")
    provider.interrupt_stream("small", after_chunks=1, error=TransientError("connection lost"))
    seen: list[str] = []
    with pytest.raises(StreamInterruptedError, match="small failed after part of the answer") as raised:
        async for delta in router.stream(ask(), scope=SCOPE):
            seen.append(delta.content)
    assert seen == ["0123456789abcdef"]
    assert isinstance(raised.value.__cause__, TransientError)
    assert provider.calls_to("large") == 0
    assert router.stats()["small"].failures == 1


async def test_a_stream_with_no_working_model_raises_before_anything_is_delivered() -> None:
    router, provider = mock_router([SMALL, LARGE])
    provider.fail("small", TransientError("down"))
    provider.fail("large", PermanentError("rejected"))
    with pytest.raises(ModelsUnavailableError) as raised:
        await collect(router, ask())
    assert [a.outcome for a in raised.value.attempts] == ["error", "error"]

    provider.fail("small", PermanentError("rejected"))
    provider.fail("large", PermanentError("rejected"))
    with pytest.raises(AllModelsFailedError):
        await collect(router, ask())


async def test_models_that_cannot_stream_are_left_out_of_streams_only() -> None:
    router, _ = mock_router([{**SMALL, "streaming": False}, LARGE])
    _, final = await collect(router, ask())
    assert final.model == "large"
    assert final.route.filtered == {"small": "no streaming"}
    assert (await router.complete(ask(), scope=SCOPE)).model == "small"


async def test_a_streamed_structured_answer_is_parsed_at_the_end() -> None:
    router, provider = mock_router([SMALL, LARGE])
    provider.reply("small", '{"label": "billing"}', "not json at all")
    _, good = await collect(router, ask(response_schema=LABEL))
    assert good.parsed == {"label": "billing"}

    # the caller has seen the text already, so there is no second model
    _, bad = await collect(router, ask(response_schema=LABEL))
    assert bad.model == "small"
    assert bad.parsed is None
    assert bad.route.attempts[0].outcome == "invalid_output"
    assert provider.calls_to("large") == 0

    strict, provider = mock_router(
        [SMALL], policy=RoutingPolicy(default=TaskPolicy(on_invalid_output="raise"))
    )
    provider.reply("small", "not json")
    with pytest.raises(InvalidOutputError):
        await collect(strict, ask(response_schema=LABEL))


async def test_a_listener_that_stops_early_leaves_the_router_healthy() -> None:
    clock = FakeClock()
    router, provider = mock_router(
        [SMALL], clock=clock, breaker=BreakerConfig(failure_threshold=1, cooldown_seconds=5)
    )
    provider.fail("small", TransientError("down"))
    with pytest.raises(ModelsUnavailableError):
        await collect(router, ask())
    clock.advance(5)

    provider.reply("small", "0123456789abcdef0123456789abcdef")
    stream = router.stream(ask(), scope=SCOPE)
    first = await anext(stream)
    assert first.content == "0123456789abcdef"
    await stream.aclose()  # type: ignore[attr-defined]
    # the trial call of the half-open breaker was answered, so the breaker closes
    assert router.stats()["small"].breaker is BreakerState.CLOSED
    assert (await router.complete(ask(), scope=SCOPE)).model == "small"


async def test_a_stream_that_does_not_start_in_time_moves_on() -> None:
    router, provider = mock_router(
        [SMALL, LARGE], policy=RoutingPolicy(default=TaskPolicy(timeout_seconds=0.05))
    )
    provider.hold("small")
    _, final = await collect(router, ask())
    assert [(a.model, a.outcome) for a in final.route.attempts] == [("small", "timeout"), ("large", "ok")]
    provider.release()


async def test_rules_and_the_cache_answer_streams_in_one_piece() -> None:
    router, provider = mock_router([SMALL], policy=RoutingPolicy(default=TaskPolicy(cache="exact")))
    _, fresh = await collect(router, ask())
    assert not fresh.route.cache_hit
    cached_pieces, cached = await collect(router, ask())
    assert cached.route.cache_hit
    assert cached_pieces == ["small: Is the invoice paid?"]
    assert cached.cost_usd == 0
    # a completed call and a stream share the cache
    assert (await router.complete(ask(), scope=SCOPE)).route.cache_hit
    assert len(provider.calls) == 1

    router.add_rule("fixed", lambda request: "by rule")
    rule_pieces, ruled = await collect(router, ask("anything"))
    assert (rule_pieces, ruled.route.rule) == (["by rule"], "fixed")


async def test_streams_are_not_hedged_and_respect_max_attempts() -> None:
    policy = RoutingPolicy(default=TaskPolicy(hedge=HedgePolicy(delay_ms=0), max_attempts=1))
    router, provider = mock_router([SMALL, LARGE], policy=policy)
    provider.fail("small", TransientError("down"))
    with pytest.raises(ModelsUnavailableError) as raised:
        await collect(router, ask())
    assert [a.model for a in raised.value.attempts] == ["small"]
    _, final = await collect(router, ask())
    assert not final.route.hedged


async def test_an_adapter_whose_stream_has_no_final_piece_still_gets_a_response() -> None:
    class Bare(BaseProvider):
        name = "bare"

        async def stream(self, model: ModelSpec, request: ModelRequest):  # type: ignore[no-untyped-def,override]
            yield ModelDelta(content="Hello ")
            yield ModelDelta(content="there")

    class Empty(BaseProvider):
        name = "empty"

        async def stream(self, model: ModelSpec, request: ModelRequest):  # type: ignore[no-untyped-def,override]
            return
            yield  # pragma: no cover

    catalog = ModelCatalog(
        [
            ModelSpec(id="nothing", provider="empty", quality=0.9),
            ModelSpec(id="plain", provider="bare", price=Pricing(input=1, output=1)),
        ]
    )
    router = Router(catalog, [Bare(), Empty()], clock=FakeClock())
    pieces, final = await collect(router, ask())
    assert pieces == ["Hello ", "there"]
    assert final.content == "Hello there"
    assert final.usage == TokenUsage(input_tokens=9, output_tokens=3)
    assert [(a.model, a.outcome) for a in final.route.attempts] == [("nothing", "error"), ("plain", "ok")]
    assert final.route.attempts[0].error == "the stream ended before it delivered anything"


# -- embeddings --------------------------------------------------------------------------------

EMBED = {"id": "embed", "kind": "embedding", "dimensions": 8, "price": {"input": 0.5}}


async def test_texts_become_vectors_and_the_call_is_priced_and_recorded() -> None:
    router, provider = mock_router([SMALL, EMBED])
    response = await router.embed(EmbeddingRequest(inputs=["refund policy", "weather"]), scope=SCOPE)
    assert len(response.vectors) == 2
    assert all(len(vector) == 8 for vector in response.vectors)
    assert (response.model, response.provider) == ("embed", "mock")
    assert response.usage.input_tokens == 6
    assert response.cost_usd == pytest.approx(6 * 0.5 / 1_000_000)
    assert (await router.spend("tenant-a"))["embed"].tokens == 6
    assert provider.calls[0].kind == "embed"


async def test_an_embedding_request_can_name_its_model() -> None:
    router, _ = mock_router([SMALL, EMBED, {**EMBED, "id": "embed-2", "dimensions": 16}])
    assert (
        await router.embed(EmbeddingRequest(inputs=["x"], model="embed-2"), scope=SCOPE)
    ).model == "embed-2"
    with pytest.raises(NoRouteError) as unknown:
        await router.embed(EmbeddingRequest(inputs=["x"], model="missing"), scope=SCOPE)
    assert unknown.value.filtered == {"missing": "not an embedding model in the catalog"}
    with pytest.raises(NoRouteError):
        await router.embed(EmbeddingRequest(inputs=["x"], model="small"), scope=SCOPE)
    with pytest.raises(NoRouteError) as wrong_size:
        await router.embed(EmbeddingRequest(inputs=["x"], model="embed", dimensions=16), scope=SCOPE)
    assert wrong_size.value.filtered == {"embed": "produces 8 dimensions, not 16"}


async def test_the_router_refuses_to_choose_between_vector_spaces() -> None:
    models = [EMBED, {**EMBED, "id": "other-embed"}]
    router, _ = mock_router(models)
    with pytest.raises(NoRouteError, match="vector spaces: embed, other-embed"):
        await router.embed(EmbeddingRequest(inputs=["x"]), scope=SCOPE)

    restricted = RoutingPolicy(tasks={"embedding": TaskPolicy(models=("other-embed",))})
    router, _ = mock_router(models, policy=restricted)
    assert (await router.embed(EmbeddingRequest(inputs=["x"]), scope=SCOPE)).model == "other-embed"

    # the dimensions a caller asks for can settle it as well
    router, _ = mock_router([EMBED, {**EMBED, "id": "wide", "dimensions": 32}])
    assert (await router.embed(EmbeddingRequest(inputs=["x"], dimensions=32), scope=SCOPE)).model == "wide"


async def test_embeddings_fall_back_only_inside_one_vector_space() -> None:
    clock = FakeClock()
    one, two = MockProvider("one", clock=clock), MockProvider("two", clock=clock)
    catalog = ModelCatalog(
        [
            ModelSpec(id="embed-one", provider="one", kind="embedding", dimensions=8, vector_space="e5"),
            ModelSpec(
                id="embed-two", provider="two", kind="embedding", dimensions=8, vector_space="e5", quality=0.4
            ),
            ModelSpec(id="unrelated", provider="two", kind="embedding", dimensions=8),
        ]
    )
    router = Router(catalog, [one, two], clock=clock)
    request = EmbeddingRequest(inputs=["refund policy"], model="embed-one")
    expected = (await router.embed(request, scope=SCOPE)).vectors

    one.fail("embed-one", TransientError("down"))
    fallback = await router.embed(request, scope=SCOPE)
    assert fallback.model == "embed-two"
    assert fallback.vectors == expected

    one.fail("embed-one", TransientError("down"))
    two.fail("embed-two", TransientError("down"))
    with pytest.raises(ModelsUnavailableError) as raised:
        await router.embed(request, scope=SCOPE)
    assert [a.model for a in raised.value.attempts] == ["embed-one", "embed-two"]
    assert two.calls_to("unrelated") == 0


async def test_a_provider_that_returns_the_wrong_vectors_fails_the_call() -> None:
    class Short(BaseProvider):
        name = "short"

        async def embed(self, model: ModelSpec, request: EmbeddingRequest) -> EmbeddingResponse:
            return EmbeddingResponse(vectors=[[0.0] * 8])

    class Narrow(BaseProvider):
        name = "narrow"

        async def embed(self, model: ModelSpec, request: EmbeddingRequest) -> EmbeddingResponse:
            return EmbeddingResponse(vectors=[[0.0] * 4 for _ in request.inputs])

    for provider, problem in (
        (Short(), "returned 1 vectors for 2 texts"),
        (Narrow(), "do not have 8 dimensions"),
    ):
        catalog = ModelCatalog(
            [ModelSpec(id="embed", provider=provider.name, kind="embedding", dimensions=8)]
        )
        router = Router(catalog, [provider], clock=FakeClock())
        with pytest.raises(AllModelsFailedError, match=problem):
            await router.embed(EmbeddingRequest(inputs=["a", "b"]), scope=SCOPE)


async def test_no_texts_need_no_call_and_usage_is_estimated_when_missing() -> None:
    router, provider = mock_router([EMBED])
    empty = await router.embed(EmbeddingRequest(inputs=[]), scope=SCOPE)
    assert (empty.vectors, empty.model) == ([], "embed")
    assert provider.calls == []

    class Silent(BaseProvider):
        name = "silent"

        async def embed(self, model: ModelSpec, request: EmbeddingRequest) -> EmbeddingResponse:
            return EmbeddingResponse(vectors=[[1.0] * 8 for _ in request.inputs])

    catalog = ModelCatalog(
        [ModelSpec(id="embed", provider="silent", kind="embedding", dimensions=8, price=Pricing(input=2))]
    )
    quiet = Router(catalog, [Silent()], clock=FakeClock())
    response = await quiet.embed(EmbeddingRequest(inputs=["x" * 40]), scope=SCOPE)
    assert response.usage.input_tokens == 10
    assert response.cost_usd == pytest.approx(10 * 2 / 1_000_000)


async def test_tenant_rules_and_budgets_apply_to_embeddings() -> None:
    policy = RoutingPolicy(
        tenants={
            "eu": TenantPolicy(data_residency="eu"),
            "capped": TenantPolicy(budget=SpendLimit(max_tokens=10)),
        }
    )
    router, _ = mock_router([EMBED], policy=policy)
    with pytest.raises(NoRouteError) as raised:
        await router.embed(EmbeddingRequest(inputs=["x"]), scope=Scope.system("eu"))
    assert raised.value.filtered == {"embed": "does not keep data in eu"}

    capped = Scope.system("capped")
    await router.embed(EmbeddingRequest(inputs=["x" * 36]), scope=capped)
    with pytest.raises(CallOverBudgetError):
        await router.embed(EmbeddingRequest(inputs=["x" * 36]), scope=capped)
    # one token is left, and a text of one token still fits
    await router.embed(EmbeddingRequest(inputs=["x"]), scope=capped)
    with pytest.raises(BudgetExceededError, match="tokens used 10 of 10"):
        await router.embed(EmbeddingRequest(inputs=["x"]), scope=capped)


async def test_memory_can_embed_through_the_router() -> None:
    router, _ = mock_router([SMALL, EMBED])
    embedder = GatewayEmbedder(router, model="embed", dimensions=8, batch_size=2)
    vectors = await embedder.embed(["one", "two", "three"], scope=SCOPE)
    assert len(vectors) == 3
    assert all(len(vector) == 8 for vector in vectors)
    assert embedder.name == "embed-8"
    assert (await router.spend("tenant-a"))["embed"].calls == 2
