"""Send a model call through the router and read how it was routed.

Three models at two providers are in the catalog. The router picks one for the call and
says in the response which models it considered, in what order, and why.

Both providers are scripted stand-ins, so the script needs no key and no network. The
prices and quality figures are made up.

Run it from the repository root::

    uv run python examples/routing/first_route.py
"""

from __future__ import annotations

import asyncio

from honeyguide.core import Message, ModelRequest, Scope
from honeyguide.core.clock import FakeClock
from honeyguide.routing import MockProvider, ModelCatalog, ModelSpec, Pricing, Router

SCOPE = Scope.system("acme")

# --8<-- [start:catalog]
catalog = ModelCatalog(
    [
        ModelSpec(
            id="small",
            provider="alpha",
            price=Pricing(input=0.2, output=0.8),
            quality=0.72,
            latency_ms=400,
        ),
        ModelSpec(
            id="medium",
            provider="beta",
            price=Pricing(input=1.0, output=4.0),
            quality=0.82,
            latency_ms=1200,
        ),
        ModelSpec(
            id="large",
            provider="alpha",
            price=Pricing(input=4.0, output=20.0),
            quality=0.93,
            latency_ms=2500,
        ),
    ]
)
# --8<-- [end:catalog]


async def main() -> None:
    # --8<-- [start:router]
    clock = FakeClock()
    alpha = MockProvider("alpha", clock=clock, catalog_latency=True)
    beta = MockProvider("beta", clock=clock, catalog_latency=True)
    router = Router(catalog, [alpha, beta], clock=clock)
    # --8<-- [end:router]

    # --8<-- [start:call]
    request = ModelRequest(
        messages=[Message.user("Summarise the open questions on the Globex account.")],
        task_type="account_summary",
    )
    response = await router.complete(request, scope=SCOPE)
    print(f"answered by {response.model} at {response.provider}")
    print(f"tokens: {response.usage.input_tokens} in, {response.usage.output_tokens} out")
    print(f"cost: ${response.cost_usd:.8f}")
    print(f"tried in this order: {response.route.candidates}")
    print(f"scores: {response.route.scores}")
    # --8<-- [end:call]

    # --8<-- [start:explain]
    plan = await router.explain(request.model_copy(update={"latency_class": "batch"}), scope=SCOPE)
    print(f"\nfor a batch call the order would be: {plan.candidates}")
    # --8<-- [end:explain]

    await router.aclose()


if __name__ == "__main__":
    asyncio.run(main())
