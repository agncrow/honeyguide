"""Answer without a model when you can: deterministic rules and two caches.

A rule is plain code that answers a request before any model is chosen. The exact cache
serves a stored answer for a request that is identical to an earlier one, and the semantic
cache serves it for a request that is worded almost the same. All three cost nothing.

The provider is a scripted stand-in.

Run it from the repository root::

    uv run python examples/routing/rules_and_caches.py
"""

from __future__ import annotations

import asyncio

from honeyguide.context import HashingEmbedder
from honeyguide.core import Message, ModelRequest, ModelResponse, Scope
from honeyguide.core.clock import FakeClock
from honeyguide.routing import (
    MockProvider,
    ModelCatalog,
    ModelSpec,
    Pricing,
    Router,
    RoutingPolicy,
    SemanticCache,
    TaskPolicy,
    TenantPolicy,
)

SCOPE = Scope.system("acme")

catalog = ModelCatalog([ModelSpec(id="small", provider="mock", price=Pricing(input=0.2, output=0.8))])

SEGMENT = {
    "type": "object",
    "properties": {"segment": {"enum": ["consumer", "business"]}},
    "required": ["segment"],
}

# --8<-- [start:policy]
policy = RoutingPolicy(
    tasks={
        # answers to these questions may be reused for an hour without the caller asking
        "faq": TaskPolicy(cache="exact", cache_ttl_seconds=3600),
    },
    tenants={"initech": TenantPolicy(allow_cache=False)},
)
# --8<-- [end:policy]


def show(title: str, response: ModelResponse) -> None:
    if response.route.rule:
        source = f"rule {response.route.rule}"
    elif response.route.cache_hit:
        source = "the cache"
    else:
        source = f"model {response.model}"
    print(f"{title}: from {source}, ${response.cost_usd:.8f}")


async def main() -> None:
    clock = FakeClock()
    provider = MockProvider("mock", clock=clock)
    # --8<-- [start:router]
    router = Router(
        catalog,
        [provider],
        policy=policy,
        semantic_cache=SemanticCache(HashingEmbedder(), threshold=0.8),
        clock=clock,
    )
    # --8<-- [end:router]

    # --8<-- [start:rule]
    @router.rule(task_type="lead_segment")
    def free_mail(request: ModelRequest) -> dict[str, str] | None:
        if "@gmail.com" in request.messages[-1].content:
            return {"segment": "consumer"}
        return None  # not my case: a model answers

    def segment(email: str) -> ModelRequest:
        return ModelRequest(
            messages=[Message.user(f"Which segment is this lead in? {email}")],
            response_schema=SEGMENT,
            task_type="lead_segment",
        )

    response = await router.complete(segment("dana@gmail.com"), scope=SCOPE)
    show("a free mail address", response)
    print(f"  parsed: {response.parsed}, calls to the provider so far: {len(provider.calls)}")
    show("a company address", await router.complete(segment("dana@globex.example"), scope=SCOPE))
    plan = await router.explain(segment("lee@gmail.com"), scope=SCOPE)
    print(f"explain: rule {plan.rule} would answer")
    # --8<-- [end:rule]

    print()
    # --8<-- [start:exact]
    question = ModelRequest(
        messages=[Message.user("How do I reset my password?")],
        cache="exact",
    )
    show("first time", await router.complete(question, scope=SCOPE))
    show("the same request again", await router.complete(question, scope=SCOPE))
    reworded = ModelRequest(messages=[Message.user("How can I reset my password?")], cache="exact")
    show("one word changed", await router.complete(reworded, scope=SCOPE))
    show("another tenant", await router.complete(question, scope=Scope.system("globex")))
    clock.advance(3601)
    show("an hour later", await router.complete(question, scope=SCOPE))
    # --8<-- [end:exact]

    print()
    # --8<-- [start:task]
    faq = ModelRequest(messages=[Message.user("Where do I find my invoices?")], task_type="faq")
    show("a task type that is cached by policy", await router.complete(faq, scope=SCOPE))
    show("again", await router.complete(faq, scope=SCOPE))
    show("a tenant that allows no caching", await router.complete(faq, scope=Scope.system("initech")))
    show("again", await router.complete(faq, scope=Scope.system("initech")))
    # --8<-- [end:task]

    print()

    # --8<-- [start:semantic]
    def ask(text: str) -> ModelRequest:
        return ModelRequest(
            messages=[Message.system("You answer questions about the billing portal."), Message.user(text)],
            cache="semantic",
        )

    show("first wording", await router.complete(ask("How do I download an invoice as a PDF?"), scope=SCOPE))
    show("close wording", await router.complete(ask("How do I download invoices as PDF?"), scope=SCOPE))
    show("another question", await router.complete(ask("How do I change the billing address?"), scope=SCOPE))
    # --8<-- [end:semantic]

    print(f"\ncalls to the provider: {len(provider.calls)}")
    await router.aclose()


if __name__ == "__main__":
    asyncio.run(main())
