"""Tell the router what it may use: tenant rules, task settings and what a request needs.

The policy is plain data. The router applies it as a set of hard filters before it scores
anything, and ``explain`` reports every model that was ruled out together with the reason.

Nothing here calls a model: ``explain`` only plans. The providers are scripted stand-ins
and the prices and quality figures are made up.

Run it from the repository root::

    uv run python examples/routing/policies.py
"""

from __future__ import annotations

import asyncio

from honeyguide.core import Message, ModelRequest, ModelRequirements, Scope, ToolSpec
from honeyguide.routing import (
    MockProvider,
    ModelCatalog,
    ModelSpec,
    NoRouteError,
    Pricing,
    Router,
    RoutingPolicy,
    TaskPolicy,
    TenantPolicy,
    Weights,
)

# --8<-- [start:catalog]
catalog = ModelCatalog(
    [
        ModelSpec(
            id="small",
            provider="alpha",
            price=Pricing(input=0.2, output=0.8),
            quality=0.72,
            latency_ms=400,
            regions=("us", "eu"),
            privacy="no_training",
            context_tokens=32_000,
        ),
        ModelSpec(
            id="medium",
            provider="beta",
            price=Pricing(input=1.0, output=4.0),
            quality=0.82,
            latency_ms=1200,
            regions=("us",),
            privacy="zero_retention",
            vision=True,
        ),
        ModelSpec(
            id="large",
            provider="alpha",
            price=Pricing(input=4.0, output=20.0),
            quality=0.93,
            latency_ms=2500,
            regions=("us", "eu"),
            privacy="zero_retention",
            context_tokens=1_000_000,
        ),
        ModelSpec(
            id="plain",
            provider="beta",
            price=Pricing(input=0.1, output=0.4),
            quality=0.60,
            latency_ms=300,
            regions=("us", "eu"),
            tools=False,
            json_output=False,
        ),
    ]
)
# --8<-- [end:catalog]

# --8<-- [start:policy]
policy = RoutingPolicy(
    default=TaskPolicy(max_attempts=2),
    tasks={
        # contracts: quality first, price hardly matters, and nothing below 0.8
        "contract_review": TaskPolicy(
            min_quality=0.8,
            weights=Weights(quality=1.0, cost=0.1, latency=0.0, reliability=0.3),
        ),
        # tagging tickets is easy: keep it on the two cheapest models
        "ticket_tagging": TaskPolicy(models=("plain", "small")),
    },
    tenants={
        "globex": TenantPolicy(data_residency="eu", privacy="no_training"),
        "initech": TenantPolicy(
            allow_providers=("alpha",),
            deny_models=("large",),
            tasks={"contract_review": TaskPolicy(min_quality=0.7)},
        ),
    },
)
# --8<-- [end:policy]

router = Router(catalog, [MockProvider("alpha"), MockProvider("beta")], policy=policy)


def ask(text: str, task_type: str = "default") -> ModelRequest:
    return ModelRequest(messages=[Message.user(text)], task_type=task_type)


# --8<-- [start:show]
async def show(title: str, request: ModelRequest, tenant: str = "acme") -> None:
    plan = await router.explain(request, scope=Scope.system(tenant))
    print(title)
    print(f"  order: {plan.candidates}")
    for model, reason in plan.filtered.items():
        print(f"  not {model}: {reason}")


# --8<-- [end:show]


async def main() -> None:
    question = ask("Which clauses of this contract limit our liability?")

    # --8<-- [start:tasks]
    await show("a default call", question)
    await show("a contract review", question.model_copy(update={"task_type": "contract_review"}))
    await show("ticket tagging", ask("Tag this ticket: the invoice total is wrong.", "ticket_tagging"))
    # --8<-- [end:tasks]

    print()
    # --8<-- [start:tenants]
    await show("globex, whose data stays in the EU", question, tenant="globex")
    await show("initech, a default call", question, tenant="initech")
    await show(
        "initech, a contract review",
        question.model_copy(update={"task_type": "contract_review"}),
        tenant="initech",
    )
    # --8<-- [end:tenants]

    print()
    # --8<-- [start:requirements]
    lookup = ToolSpec(
        name="lookup_account",
        description="Find an account by name.",
        parameters={"type": "object", "properties": {"name": {"type": "string"}}, "required": ["name"]},
    )
    await show("a call that offers a tool", question.model_copy(update={"tools": [lookup]}))
    await show(
        "a call that must return JSON",
        question.model_copy(update={"response_schema": {"type": "object"}}),
    )
    await show(
        "a call with an image",
        question.model_copy(update={"requirements": ModelRequirements(vision=True)}),
    )
    await show(
        "a call that needs room for a 200,000-token document",
        question.model_copy(update={"requirements": ModelRequirements(min_context_tokens=200_000)}),
    )
    await show(
        "a call that asks for zero retention itself",
        question.model_copy(update={"requirements": ModelRequirements(privacy="zero_retention")}),
    )
    # --8<-- [end:requirements]

    print()
    # --8<-- [start:no-route]
    try:
        await router.complete(
            question.model_copy(update={"requirements": ModelRequirements(vision=True)}),
            scope=Scope.system("globex"),
        )
    except NoRouteError as error:
        print(f"NoRouteError: {error}")
    # --8<-- [end:no-route]

    await router.aclose()


if __name__ == "__main__":
    asyncio.run(main())
