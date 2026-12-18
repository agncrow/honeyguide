# honeyguide-routing

One model interface over many providers. A call says what it needs, and the router
decides which model serves it.

- **A catalog you own**: models, prices, regions, privacy guarantees and capabilities
  are configuration, in Python or in a TOML, JSON or YAML file.
- **Hard filters, then a score**: tenant rules, data residency, privacy, capabilities, a
  quality floor and the remaining budget rule models out. Quality, cost, latency and
  reliability order the rest. Every response says how it was routed.
- **Resilience**: fallback to the next model, cool-downs after rate limits, a circuit
  breaker per model, timeouts and hedging.
- **Cost control**: budgets per tenant and per workflow, cascades that ask a small model
  first, rules that answer without a model, an exact cache and a semantic cache.
- **Checked output**: answers are held to a JSON Schema and to checks of your own.
- **Measured quality**: pass rates from evaluation runs, per model and task type, used
  with their confidence interval.
- **Providers**: adapters for the Claude API (`pip install "honeyguide-routing[anthropic]"`)
  and for servers that speak the OpenAI chat format, a scripted provider for tests, and a
  one-method interface for an adapter of your own.
- **In-process or as a service**: the same gateway behind HTTP, with a client that raises
  the same errors.

```python
from honeyguide.core import Message, ModelRequest, Scope
from honeyguide.routing import MockProvider, ModelCatalog, ModelSpec, Pricing, Router

catalog = ModelCatalog(
    [
        ModelSpec(id="small", provider="mock", price=Pricing(input=0.2, output=0.8), quality=0.72),
        ModelSpec(id="large", provider="mock", price=Pricing(input=4.0, output=20.0), quality=0.93),
    ]
)
router = Router(catalog, [MockProvider("mock")])

response = await router.complete(
    ModelRequest(messages=[Message.user("Summarise the open questions.")], task_type="summary"),
    scope=Scope.system("acme"),
)
print(response.model, response.cost_usd, response.route.candidates)

# as the model gateway of the durable runtime
runtime = Runtime(db, model=router)
```

Part of [Honeyguide](https://github.com/agncrow/honeyguide), an open-source framework for reliable AI agents. See the [routing guide](https://agncrow.github.io/honeyguide/guides/routing/) and the [API reference](https://agncrow.github.io/honeyguide/reference/routing/).

Licensed under either of the MIT licence ([LICENSE-MIT](https://github.com/agncrow/honeyguide/blob/main/LICENSE-MIT)) or the Apache licence, version 2.0 ([LICENSE-APACHE](https://github.com/agncrow/honeyguide/blob/main/LICENSE-APACHE)), at your option.
