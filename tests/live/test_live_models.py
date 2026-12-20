"""Calls to live model APIs: the requests the mocked adapter tests check, sent for real.

The adapter tests play back recorded answers, so they cannot see a provider change its
API. These tests can. They spend a little money and need keys, so they run only when
asked::

    HONEYGUIDE_LIVE_TESTS=1 ANTHROPIC_API_KEY=... uv run pytest -m live tests/live -v

Each provider runs when its key is set and is skipped when it is not:

* Claude: ``ANTHROPIC_API_KEY``. The model is ``HONEYGUIDE_LIVE_ANTHROPIC_MODEL``.
* OpenAI: ``OPENAI_API_KEY``. The model is ``HONEYGUIDE_LIVE_OPENAI_MODEL``.
* Gemini, through its OpenAI-format endpoint: ``GEMINI_API_KEY``. The model is
  ``HONEYGUIDE_LIVE_GEMINI_MODEL``.
* Claude in Amazon Bedrock: an Amazon Bedrock API key in ``AWS_BEARER_TOKEN_BEDROCK``. The
  model is ``HONEYGUIDE_LIVE_BEDROCK_MODEL`` and the region ``HONEYGUIDE_LIVE_BEDROCK_REGION``.

An unset or empty model variable means the default below. Embeddings are tested for
OpenAI when ``HONEYGUIDE_LIVE_OPENAI_EMBEDDING_MODEL`` and
``HONEYGUIDE_LIVE_OPENAI_EMBEDDING_DIMENSIONS`` are set, and for Gemini with
``HONEYGUIDE_LIVE_GEMINI_EMBEDDING_MODEL`` and ``..._DIMENSIONS`` or their defaults. Claude
has no embedding API.

The workflow ``.github/workflows/live-models.yml`` runs these every night with the
repository's secrets. Assertions are loose on purpose: they check that the adapter and
the API still understand each other, not how well a model answers.
"""

from __future__ import annotations

import json
import math
import os
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass
from typing import Any

import pytest
from pydantic import BaseModel

from honeyguide.core import Agent
from honeyguide.core.llm import EmbeddingRequest, Message, ModelRequest, ModelResponse, ToolSpec
from honeyguide.core.scope import Scope
from honeyguide.routing import GEMINI_BASE_URL, ModelCatalog, ModelSpec, OpenAICompatibleProvider, Router

LIVE = os.environ.get("HONEYGUIDE_LIVE_TESTS") == "1"

pytestmark = [
    pytest.mark.live,
    pytest.mark.skipif(not LIVE, reason="live model tests run only with HONEYGUIDE_LIVE_TESTS=1"),
]

SCOPE = Scope.system("live-tests")


def _setting(name: str, default: str = "") -> str:
    return os.environ.get(name) or default


# -- the providers -------------------------------------------------------------------------


@dataclass(frozen=True)
class Live:
    """One provider as the tests reach it."""

    name: str
    key_env: str
    model: str
    build: Callable[[str], Router]
    model_string: bool = False
    """Whether ``provider:model`` names it, so an agent can be given the string."""

    def router(self) -> Router:
        if not os.environ.get(self.key_env):
            pytest.skip(f"{self.key_env} is not set")
        return self.build(self.model)


def _claude(model: str) -> Router:
    pytest.importorskip("anthropic")
    from honeyguide.routing import AnthropicProvider

    spec = ModelSpec(
        id=f"anthropic:{model}",
        provider="anthropic",
        api_model=model,
        # Current Claude models refuse a request that forces a tool call.
        forced_tool_choice=False,
        # Low effort keeps the bill small, and a declined request is retried on the
        # model the API picks, which also exercises the beta request path.
        options={"effort": "low", "refusal_fallbacks": "default"},
    )
    return Router(ModelCatalog([spec]), [AnthropicProvider()])


def _openai(model: str) -> Router:
    provider = OpenAICompatibleProvider(
        "openai",
        base_url="https://api.openai.com/v1",
        api_key_env="OPENAI_API_KEY",
        max_tokens_param="max_completion_tokens",
    )
    return Router(
        ModelCatalog([ModelSpec(id=f"openai:{model}", provider="openai", api_model=model)]), [provider]
    )


def _bedrock(model: str) -> Router:
    pytest.importorskip("anthropic")
    from honeyguide.routing import AnthropicProvider

    spec = ModelSpec(
        id=f"bedrock:{model}",
        provider="bedrock",
        api_model=model,
        forced_tool_choice=False,
        options={"effort": "low"},
    )
    region = _setting("HONEYGUIDE_LIVE_BEDROCK_REGION", "us-east-1")
    # The SDK reads the key from AWS_BEARER_TOKEN_BEDROCK, so no AWS signing is needed.
    return Router(ModelCatalog([spec]), [AnthropicProvider("bedrock", platform="bedrock", region=region)])


def _gemini_provider() -> OpenAICompatibleProvider:
    return OpenAICompatibleProvider("gemini", base_url=GEMINI_BASE_URL, api_key_env="GEMINI_API_KEY")


def _gemini(model: str) -> Router:
    spec = ModelSpec(id=f"gemini:{model}", provider="gemini", api_model=model)
    return Router(ModelCatalog([spec]), [_gemini_provider()])


PROVIDERS = [
    Live(
        "claude",
        "ANTHROPIC_API_KEY",
        _setting("HONEYGUIDE_LIVE_ANTHROPIC_MODEL", "claude-opus-5-5"),
        _claude,
        model_string=True,
    ),
    Live("openai", "OPENAI_API_KEY", _setting("HONEYGUIDE_LIVE_OPENAI_MODEL", "gpt-6-luna"), _openai, True),
    Live("gemini", "GEMINI_API_KEY", _setting("HONEYGUIDE_LIVE_GEMINI_MODEL", "gemini-3.8-flash"), _gemini),
    Live(
        "bedrock",
        "AWS_BEARER_TOKEN_BEDROCK",
        _setting("HONEYGUIDE_LIVE_BEDROCK_MODEL", "anthropic.claude-sonnet-5"),
        _bedrock,
    ),
]


@pytest.fixture(params=PROVIDERS, ids=[live.name for live in PROVIDERS])
def live(request: pytest.FixtureRequest) -> Live:
    return request.param  # type: ignore[no-any-return]


@pytest.fixture
async def router(live: Live) -> AsyncIterator[Router]:
    built = live.router()
    try:
        yield built
    finally:
        await built.aclose()


# -- chat ----------------------------------------------------------------------------------


async def test_a_plain_question_gets_a_text_answer(router: Router) -> None:
    response = await router.complete(
        ModelRequest(messages=[Message.user("Reply with the single word pong, and nothing else.")]),
        scope=SCOPE,
    )
    assert response.finish_reason == "stop", response
    assert "pong" in response.content.lower()
    assert response.usage.input_tokens > 0
    assert response.usage.output_tokens > 0


FIND_ORDER = ToolSpec(
    name="find_order",
    description="Look up an order by its id and return its status.",
    parameters={
        "type": "object",
        "properties": {"order_id": {"type": "string", "description": "The order id, such as A-100."}},
        "required": ["order_id"],
    },
)
ORDER = {"order_id": "A-100", "status": "shipped", "carrier": "UPS"}


async def test_a_tool_call_and_its_result_make_a_round_trip(router: Router) -> None:
    ask = ModelRequest(
        messages=[
            Message.system(
                "You answer questions about orders. Always look the order up with find_order first."
            ),
            Message.user("What is the status of order A-100?"),
        ],
        tools=[FIND_ORDER],
    )
    first = await router.complete(ask, scope=SCOPE)
    assert first.finish_reason == "tool_calls", first
    assert first.tool_calls, first
    for call in first.tool_calls:
        assert call.name == "find_order"
        assert str(call.arguments.get("order_id", "")).strip().upper() == "A-100"

    # The answer goes back as the provider wrote it, with anything it needs to see again,
    # followed by one result per call.
    results = [Message.tool(call.id, json.dumps(ORDER), name=call.name) for call in first.tool_calls]
    follow_up = ModelRequest(messages=[*ask.messages, first.to_message(), *results], tools=[FIND_ORDER])
    second = await router.complete(follow_up, scope=SCOPE)
    assert second.finish_reason == "stop", second
    assert "shipped" in second.content.lower()


CITY = {
    "type": "object",
    "properties": {"city": {"type": "string"}, "country": {"type": "string"}},
    "required": ["city", "country"],
    "additionalProperties": False,
}


async def test_an_answer_can_be_asked_for_in_a_json_schema(router: Router) -> None:
    response = await router.complete(
        ModelRequest(
            messages=[Message.user("What is the capital of France? Give the city and the country.")],
            response_schema=CITY,
        ),
        scope=SCOPE,
    )
    assert isinstance(response.parsed, dict), response
    assert response.parsed["city"].strip().lower() == "paris"
    assert "france" in response.parsed["country"].lower()


async def test_a_streamed_answer_arrives_in_pieces_and_adds_up(router: Router) -> None:
    pieces: list[str] = []
    final: ModelResponse | None = None
    async for delta in router.stream(
        ModelRequest(messages=[Message.user("Count from 1 to 5, with the numbers separated by spaces.")]),
        scope=SCOPE,
    ):
        if delta.done:
            final = delta.response
        else:
            pieces.append(delta.content)
    assert final is not None
    assert pieces, "the answer came in one piece at the end"
    assert "".join(pieces) == final.content
    assert "1" in final.content
    assert "5" in final.content


# -- an agent ------------------------------------------------------------------------------


class OrderAnswer(BaseModel):
    status: str
    carrier: str


def find_order(order_id: str) -> dict[str, str]:
    """Look up an order by its id and return its status and carrier."""
    return {**ORDER, "order_id": order_id}


def _orders_agent() -> Agent:
    return Agent(
        "orders",
        instructions="You answer questions about orders. Look the order up with find_order before you answer.",
        tools=[find_order],
        output_type=OrderAnswer,
    )


def _check_order_answer(result: Any) -> None:
    assert result.status.value == "completed", result.reason
    assert "find_order" in [call.name for call in result.trace.tool_calls()]
    assert isinstance(result.output, OrderAnswer)
    assert "shipped" in result.output.status.lower()
    assert "ups" in result.output.carrier.lower()


async def test_an_agent_calls_its_tool_and_answers_in_its_output_type(router: Router) -> None:
    _check_order_answer(
        await _orders_agent().run("Where is order A-100, and who is carrying it?", model=router)
    )


async def test_an_agent_can_be_given_the_model_by_name(live: Live) -> None:
    if not live.model_string:
        pytest.skip(f"{live.name} is not one of the providers a model string can name")
    if not os.environ.get(live.key_env):
        pytest.skip(f"{live.key_env} is not set")
    if live.name == "claude":
        pytest.importorskip("anthropic")
    prefix = {"claude": "anthropic", "openai": "openai"}[live.name]
    result = await _orders_agent().run(
        "Where is order A-100, and who is carrying it?", model=f"{prefix}:{live.model}"
    )
    _check_order_answer(result)


# -- embeddings ----------------------------------------------------------------------------


def _cosine(a: list[float], b: list[float]) -> float:
    dot = sum(x * y for x, y in zip(a, b, strict=True))
    return dot / (math.sqrt(sum(x * x for x in a)) * math.sqrt(sum(y * y for y in b)))


def _embedding_router(name: str) -> tuple[Router, int]:
    if name == "openai":
        if not os.environ.get("OPENAI_API_KEY"):
            pytest.skip("OPENAI_API_KEY is not set")
        model = _setting("HONEYGUIDE_LIVE_OPENAI_EMBEDDING_MODEL")
        dimensions = _setting("HONEYGUIDE_LIVE_OPENAI_EMBEDDING_DIMENSIONS")
        if not model or not dimensions:
            pytest.skip(
                "set HONEYGUIDE_LIVE_OPENAI_EMBEDDING_MODEL and ..._DIMENSIONS to test OpenAI embeddings"
            )
        provider = OpenAICompatibleProvider(
            "openai", base_url="https://api.openai.com/v1", api_key_env="OPENAI_API_KEY"
        )
    else:
        if not os.environ.get("GEMINI_API_KEY"):
            pytest.skip("GEMINI_API_KEY is not set")
        model = _setting("HONEYGUIDE_LIVE_GEMINI_EMBEDDING_MODEL", "gemini-embedding-001")
        dimensions = _setting("HONEYGUIDE_LIVE_GEMINI_EMBEDDING_DIMENSIONS", "3072")
        provider = _gemini_provider()
    spec = ModelSpec(
        id=f"{name}:{model}", provider=name, api_model=model, kind="embedding", dimensions=int(dimensions)
    )
    return Router(ModelCatalog([spec]), [provider]), int(dimensions)


@pytest.mark.parametrize("name", ["openai", "gemini"])
async def test_texts_turn_into_vectors_that_put_like_meanings_close(name: str) -> None:
    router, dimensions = _embedding_router(name)
    try:
        response = await router.embed(
            EmbeddingRequest(
                inputs=["The invoice is paid.", "The payment went through.", "It is snowing in Oslo."]
            ),
            scope=SCOPE,
        )
    finally:
        await router.aclose()
    assert len(response.vectors) == 3
    assert all(len(vector) == dimensions for vector in response.vectors)
    paid, payment, snow = response.vectors
    assert _cosine(paid, payment) > _cosine(paid, snow)
