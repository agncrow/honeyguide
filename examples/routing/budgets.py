"""Cap what a tenant and a workflow may spend on model calls.

The router records the cost of every call in a ledger and checks the tenant's budget, and
the budget of the workflow the call belongs to, before it makes the next one. While money
is left it steers towards models that still fit; when nothing fits it refuses the call.

The provider is a scripted stand-in and the prices are made up.

Run it from the repository root::

    uv run python examples/routing/budgets.py
"""

from __future__ import annotations

import asyncio

from honeyguide.core import CallContext, Message, ModelRequest, ModelResponse, Scope
from honeyguide.core.clock import FakeClock
from honeyguide.core.errors import BudgetExceededError
from honeyguide.routing import (
    CallOverBudgetError,
    MockProvider,
    ModelCatalog,
    ModelSpec,
    Pricing,
    Router,
    RoutingPolicy,
    SpendLimit,
    TaskPolicy,
    TenantPolicy,
    Weights,
)

SCOPE = Scope.system("acme")

catalog = ModelCatalog(
    [
        ModelSpec(id="small", provider="mock", price=Pricing(input=0.2, output=0.8), quality=0.72),
        ModelSpec(id="large", provider="mock", price=Pricing(input=4.0, output=20.0), quality=0.93),
    ]
)

# --8<-- [start:policy]
policy = RoutingPolicy(
    # quality counts most here, so the large model is the first choice while it is affordable
    default=TaskPolicy(
        weights=Weights(quality=1.0, cost=0.1, latency=0.0, reliability=0.3),
        expected_output_tokens=400,
    ),
    tenants={
        "acme": TenantPolicy(
            budget=SpendLimit(max_cost_usd=0.025),  # per day, the default window
            workflow_budgets={
                "nightly_digest": SpendLimit(max_tokens=1_000, window_seconds=3600),
            },
        )
    },
)
# --8<-- [end:policy]


def show(title: str, response: ModelResponse) -> None:
    print(f"{title}: {response.model}, {response.usage.total} tokens, ${response.cost_usd:.6f}")
    for model, reason in response.route.filtered.items():
        print(f"  not {model}: {reason}")


async def main() -> None:
    clock = FakeClock()
    provider = MockProvider("mock", clock=clock, respond=lambda request, model: "word " * 400)
    router = Router(catalog, [provider], policy=policy, clock=clock)
    request = ModelRequest(messages=[Message.user("Summarise the open questions on the Globex account.")])

    # --8<-- [start:tenant]
    show("first call", await router.complete(request, scope=SCOPE))
    show("second call", await router.complete(request, scope=SCOPE))
    show("third call", await router.complete(request, scope=SCOPE))
    for model, spend in (await router.spend("acme")).items():
        print(f"spent on {model}: calls {spend.calls}, tokens {spend.tokens}, ${spend.cost_usd:.6f}")
    # --8<-- [end:tenant]

    print()
    # --8<-- [start:too-large]
    long_answer = request.model_copy(update={"max_tokens": 8_000})
    try:
        await router.complete(long_answer, scope=SCOPE)
    except CallOverBudgetError as error:
        print(f"{type(error).__name__}: {error}")
    # --8<-- [end:too-large]

    print()
    # --8<-- [start:workflow]
    digest = CallContext(workflow="nightly_digest")
    for number in (1, 2, 3):
        try:
            show(f"digest call {number}", await router.complete(request, scope=SCOPE, context=digest))
        except BudgetExceededError as error:
            print(f"digest call {number}: {type(error).__name__}: {error}")
            print(f"  limit: {error.limit}, used {error.used:g} of {error.allowed:g}, scope: {error.scope}")

    # spending is kept per minute, so a window is rounded out to a whole minute
    clock.advance(3600 + 60)
    show("an hour later", await router.complete(request, scope=SCOPE, context=digest))
    # --8<-- [end:workflow]

    print()
    # --8<-- [start:used-up]
    while True:
        try:
            await router.complete(request, scope=SCOPE)
        except BudgetExceededError as error:
            print(f"{type(error).__name__}: {error}")
            break
    total = sum(spend.cost_usd for spend in (await router.spend("acme")).values())
    print(f"spent today: ${total:.6f}")
    clock.advance(86_400 + 60)
    show("the next day", await router.complete(request, scope=SCOPE))
    # --8<-- [end:used-up]

    await router.aclose()


if __name__ == "__main__":
    asyncio.run(main())
