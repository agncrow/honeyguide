"""Point the catalog at real providers.

Two adapters ship with the package: one for the Claude API, built on the official
``anthropic`` SDK (install ``honeyguide-routing[anthropic]``), and one for any server
that speaks the OpenAI chat format. An adapter of your own is a class with one method.

This script builds a gateway from ``production.toml`` and plans a few calls. It makes no
network call and needs no real key: building a provider only stores its settings, and
``explain`` plans without calling a model. The last part calls an adapter written here.

Run it from the repository root::

    uv run python examples/routing/real_providers.py
"""

from __future__ import annotations

import asyncio
from pathlib import Path

from honeyguide.core import Message, ModelRequest, ModelResponse, Scope, TokenUsage, ToolSpec
from honeyguide.core.errors import PermanentError
from honeyguide.routing import (
    AnthropicProvider,
    BaseProvider,
    ModelCatalog,
    ModelSpec,
    OpenAICompatibleProvider,
    Pricing,
    Router,
    gateway_from_config,
)

CONFIG = Path(__file__).with_name("production.toml")
SCOPE = Scope.system("acme")


# --8<-- [start:own]
class KeywordProvider(BaseProvider):
    """An adapter of your own: implement ``complete`` and inherit the rest.

    This one calls no API. It "answers" with the three longest words of the question.
    """

    name = "keywords"

    async def complete(self, model: ModelSpec, request: ModelRequest) -> ModelResponse:
        text = request.messages[-1].text()
        if not text.strip():
            # the four error types tell the router what to do next; this one says "do not retry"
            raise PermanentError("the request is empty")
        words = sorted(set(text.lower().strip("?.!").split()), key=lambda word: (-len(word), word))
        answer = ", ".join(words[:3])
        usage = TokenUsage(input_tokens=len(text.split()), output_tokens=len(answer.split()))
        return ModelResponse(content=answer, usage=usage)


# --8<-- [end:own]


async def main() -> None:
    # --8<-- [start:config]
    router = gateway_from_config(
        CONFIG,
        # the process environment is read when `env` is left out
        env={"ANTHROPIC_API_KEY": "placeholder", "INHOUSE_API_KEY": "placeholder"},
    )
    assert isinstance(router, Router)
    for name, provider in router.providers.items():
        print(f"provider {name}: {type(provider).__name__}")
    for spec in router.catalog:
        print(f"model {spec.id}: {spec.name_at_provider} at {spec.provider}")
    # --8<-- [end:config]

    print()
    # --8<-- [start:plan]
    question = ModelRequest(messages=[Message.user("Which clauses limit our liability?")])
    plan = await router.explain(question, scope=SCOPE)
    print(f"a default call: {plan.candidates}")

    tagging = question.model_copy(update={"task_type": "ticket_tagging"})
    plan = await router.explain(tagging, scope=SCOPE)
    print(f"ticket tagging, a cascade: {plan.candidates}")

    lookup = ToolSpec(name="lookup_account", description="Find an account by name.")
    forced = question.model_copy(update={"tools": [lookup], "tool_choice": "required"})
    plan = await router.explain(forced, scope=SCOPE)
    print(f"a call that forces a tool: {plan.candidates}")
    for model, reason in plan.filtered.items():
        print(f"  not {model}: {reason}")
    # --8<-- [end:plan]
    await router.aclose()

    print()
    # --8<-- [start:code]
    # The same set-up in code.
    claude = AnthropicProvider(api_key="placeholder")  # without api_key, the SDK reads the environment
    inhouse = OpenAICompatibleProvider(
        "inhouse",
        base_url="http://models.internal.example:8000/v1",
        api_key_env="INHOUSE_API_KEY",
        structured_output="json_object",
    )
    catalog = ModelCatalog(
        [
            ModelSpec(
                id="claude-opus",
                provider="anthropic",
                api_model="claude-opus-5-5",
                context_tokens=1_000_000,
                max_output_tokens=128_000,
                forced_tool_choice=False,
                price=Pricing(input=4.0, output=20.0, cache_read=0.2, cache_write=5.0),
                options={"refusal_fallbacks": "default"},
            ),
            ModelSpec(
                id="inhouse-small",
                provider="inhouse",
                api_model="the-name-your-server-uses",
                context_tokens=32_000,
                price=Pricing(input=0.05, output=0.05),
            ),
        ]
    )
    in_code = Router(catalog, [claude, inhouse])
    print(f"built in code: {sorted(in_code.providers)} serve {[spec.id for spec in in_code.catalog]}")
    # --8<-- [end:code]
    await in_code.aclose()

    print()
    # --8<-- [start:own-call]
    own = Router(
        ModelCatalog(
            [ModelSpec(id="keywords-v1", provider="keywords", price=Pricing(input=1.0, output=1.0))]
        ),
        [KeywordProvider()],
    )
    response = await own.complete(
        ModelRequest(messages=[Message.user("Which clauses limit our liability?")]), scope=SCOPE
    )
    print(f"your own adapter: {response.model} answered {response.content!r}")
    print(f"  tokens: {response.usage.total}, cost: ${response.cost_usd:.8f}")
    # --8<-- [end:own-call]
    await own.aclose()


if __name__ == "__main__":
    asyncio.run(main())
