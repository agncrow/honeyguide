"""Models named as provider:model: a router for one model, and requests that name a model so."""

from __future__ import annotations

import json

import httpx
import pytest

from honeyguide.core.errors import ConfigurationError
from honeyguide.core.llm import Message, ModelRequest
from honeyguide.core.scope import Scope
from honeyguide.routing import (
    AnthropicProvider,
    ModelCatalog,
    ModelSpec,
    NoRouteError,
    OpenAICompatibleProvider,
    Router,
    RoutingPolicy,
)
from honeyguide.routing.testing import mock_router

SCOPE = Scope.system("tenant-a")


def ask(**fields: object) -> ModelRequest:
    return ModelRequest(messages=[Message.user("Is the invoice paid?")], **fields)  # type: ignore[arg-type]


async def test_a_router_for_one_claude_model_needs_only_its_name(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    router = Router.for_model("anthropic:claude-sonnet-5-5")

    (spec,) = list(router.catalog)
    assert (spec.id, spec.provider, spec.api_model) == (
        "anthropic:claude-sonnet-5-5",
        "anthropic",
        "claude-sonnet-5-5",
    )
    # Several current models reject a request that forces a tool call.
    assert spec.forced_tool_choice is False
    assert isinstance(router.providers["anthropic"], AnthropicProvider)
    await router.aclose()


async def test_a_router_for_an_openai_model_calls_openai_with_the_key_from_the_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
    router = Router.for_model("openai:some-model")
    sent: list[httpx.Request] = []

    def server(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        answer = {"role": "assistant", "content": "Yes."}
        return httpx.Response(
            200,
            json={
                "id": "chatcmpl-1",
                "choices": [{"index": 0, "message": answer, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 12, "completion_tokens": 2, "total_tokens": 14},
            },
        )

    provider = router.providers["openai"]
    assert isinstance(provider, OpenAICompatibleProvider)
    await provider.aclose()
    provider._client = httpx.AsyncClient(transport=httpx.MockTransport(server))

    response = await router.complete(ask(max_tokens=50), scope=SCOPE)

    assert (response.content, response.model) == ("Yes.", "openai:some-model")
    (request,) = sent
    assert str(request.url) == "https://api.openai.com/v1/chat/completions"
    assert request.headers["authorization"] == "Bearer sk-test"
    body = json.loads(request.content)
    assert body["model"] == "some-model"
    assert body["max_completion_tokens"] == 50
    assert "max_tokens" not in body
    await router.aclose()


def test_a_name_without_a_provider_is_refused_with_an_example() -> None:
    with pytest.raises(ConfigurationError, match="'anthropic:claude-sonnet-5-5'"):
        Router.for_model("claude-sonnet-5-5")
    with pytest.raises(ConfigurationError, match="provider:model"):
        Router.for_model("anthropic:")


def test_a_provider_that_cannot_be_named_by_a_string_is_refused() -> None:
    with pytest.raises(ConfigurationError, match=r"'anthropic:' or 'openai:'.*ModelCatalog"):
        Router.for_model("mistral:large")


async def test_other_settings_go_to_the_router(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
    policy = RoutingPolicy(default_quality=0.6)
    router = Router.for_model("openai:some-model", policy=policy)
    assert router.policy is policy
    await router.aclose()


def test_the_catalog_finds_a_model_by_its_id_or_by_provider_and_name() -> None:
    sonnet = ModelSpec(id="sonnet", provider="anthropic", api_model="claude-sonnet-5-5")
    small = ModelSpec(id="small", provider="local")
    catalog = ModelCatalog([sonnet, small])

    assert catalog.resolve("sonnet") is sonnet
    assert catalog.resolve("anthropic:claude-sonnet-5-5") is sonnet
    # Without an api_model, the provider's name for a model is its id.
    assert catalog.resolve("local:small") is small
    assert catalog.resolve("anthropic:claude-opus-5-5") is None
    assert catalog.resolve("unknown") is None


def test_a_name_two_entries_share_finds_neither() -> None:
    catalog = ModelCatalog(
        [
            ModelSpec(id="sonnet-eu", provider="anthropic", api_model="claude-sonnet-5-5", regions=("eu",)),
            ModelSpec(id="sonnet-us", provider="anthropic", api_model="claude-sonnet-5-5", regions=("us",)),
        ]
    )
    assert catalog.resolve("anthropic:claude-sonnet-5-5") is None
    assert catalog.resolve("sonnet-eu") is not None


async def test_a_request_can_name_its_model_by_provider_and_name() -> None:
    router, provider = mock_router([{"id": "small", "api_model": "s-1"}, {"id": "large", "api_model": "l-1"}])

    response = await router.complete(ask(model="mock:l-1"), scope=SCOPE)

    assert response.model == "large"
    assert response.route.pinned
    assert provider.calls_to("small") == 0


async def test_a_request_that_names_a_model_the_catalog_lacks_is_refused() -> None:
    router, _ = mock_router(["small"])
    with pytest.raises(NoRouteError, match="'mock:other'") as caught:
        await router.complete(ask(model="mock:other"), scope=SCOPE)
    assert caught.value.filtered == {"mock:other": "not in the catalog"}
