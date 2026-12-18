# honeyguide.routing

Model routing: the router, the catalog, the policy, budgets, caches, rules, the provider
adapters, the gateway service and the test helpers. The
[routing guide](../guides/routing.md) explains how the parts work together.

```python
from honeyguide.routing import ModelCatalog, ModelSpec, Pricing, Router, RoutingPolicy
```

The types that cross package boundaries, such as `ModelRequest`, `ModelResponse`,
`RouteInfo` and `QualityStore`, are part of [honeyguide.core](core.md#models).

## The router

::: honeyguide.routing.router.Router

::: honeyguide.routing.health.ModelStats

## The catalog

::: honeyguide.routing.catalog.ModelCatalog

::: honeyguide.routing.catalog.ModelSpec

::: honeyguide.routing.catalog.Pricing

## Policy

::: honeyguide.routing.policy.RoutingPolicy

::: honeyguide.routing.policy.TaskPolicy

::: honeyguide.routing.policy.TenantPolicy

::: honeyguide.routing.policy.Weights

::: honeyguide.routing.policy.HedgePolicy

::: honeyguide.routing.policy.CascadePolicy

::: honeyguide.routing.policy.SpendLimit

## Budgets

::: honeyguide.routing.budgets.Spend

::: honeyguide.routing.budgets.SpendLedger

::: honeyguide.routing.budgets.InMemorySpendLedger
    options:
      members: false

::: honeyguide.routing.budgets.DbSpendLedger
    options:
      members: false

## Rules and checks

::: honeyguide.routing.rules.Rule

::: honeyguide.routing.rules.RuleResult

::: honeyguide.routing.router.OutputCheck

::: honeyguide.routing.router.CheckResult

## Caches

::: honeyguide.routing.cache.ResponseCache

::: honeyguide.routing.cache.InMemoryResponseCache
    options:
      members: false

::: honeyguide.routing.cache.SemanticCache

::: honeyguide.routing.cache.TextEmbedder

::: honeyguide.routing.cache.exact_key

::: honeyguide.routing.cache.semantic_parts

## Providers

::: honeyguide.routing.providers.base.Provider

::: honeyguide.routing.providers.base.BaseProvider
    options:
      members: false

::: honeyguide.routing.providers.anthropic.AnthropicProvider
    options:
      members: false

::: honeyguide.routing.providers.openai_compatible.OpenAICompatibleProvider
    options:
      members: false

::: honeyguide.routing.providers.mock.MockProvider
    options:
      members:
        - reply
        - "on"
        - fail
        - recover
        - latency
        - hold
        - release
        - interrupt_stream
        - set_healthy
        - calls_to
        - calls

::: honeyguide.routing.providers.mock.MockCall

::: honeyguide.routing.providers.base.estimate_tokens

::: honeyguide.routing.providers.base.request_tokens

## Configuration and the gateway service

::: honeyguide.routing.config.gateway_from_config

::: honeyguide.routing.server.gateway_app

::: honeyguide.routing.remote.RemoteGateway
    options:
      members:
        - health
        - aclose

## Selection

The pure function behind every routing decision. Application code rarely needs it
directly. It is useful for testing a policy without a router.

::: honeyguide.routing.selection.select

::: honeyguide.routing.selection.Selection

::: honeyguide.routing.selection.Candidate

::: honeyguide.routing.selection.Need

::: honeyguide.routing.selection.Remaining

## Errors

::: honeyguide.routing.errors.NoRouteError

::: honeyguide.routing.errors.CallOverBudgetError

::: honeyguide.routing.errors.ModelsRateLimitedError

::: honeyguide.routing.errors.ModelsUnavailableError

::: honeyguide.routing.errors.AllModelsFailedError

::: honeyguide.routing.errors.InvalidOutputError

::: honeyguide.routing.errors.StreamInterruptedError

::: honeyguide.routing.errors.ProviderAccessError

## Test helpers

`honeyguide.routing.testing` is a pytest plugin. Enable it together with the core plugin:

```python
pytest_plugins = ["honeyguide.core.testing", "honeyguide.routing.testing"]
```

It provides the fixture `routing_db`: the test database with the tables of the spend
ledger and the quality store.

::: honeyguide.routing.testing.mock_router
