<p align="center"><img src="https://raw.githubusercontent.com/agncrow/honeyguide/main/assets/honeyguide.svg" width="96" alt="Honeyguide"></p>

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
- **Providers**: adapters for the Claude API and for servers that speak the OpenAI chat
  format, a scripted provider for tests, and a one-method interface for an adapter of
  your own.
- **In-process or as a service**: the same gateway behind HTTP, with a client that raises
  the same errors.

## Install

```bash
pip install honeyguide-routing
pip install "honeyguide-routing[anthropic]"  # with the Claude SDK
pip install "honeyguide-routing[yaml]"       # for a catalog in YAML
```

Servers that speak the OpenAI chat format need no extra. Most projects install
[`honeyguide`](https://pypi.org/project/honeyguide/), which brings every Honeyguide
package and the `honeyguide` command.

## A quick look

A catalog of two models, a router over them, and a call that says how it was routed. The
provider here is a scripted stand-in, so this needs no key:

```python
from honeyguide.core import Message, ModelRequest, Scope
from honeyguide.routing import MockProvider, ModelCatalog, ModelSpec, Pricing, Router

catalog = ModelCatalog(
    [
        ModelSpec(
            id="small", provider="mock", price=Pricing(input=0.2, output=0.8), quality=0.72
        ),
        ModelSpec(
            id="large", provider="mock", price=Pricing(input=4.0, output=20.0), quality=0.93
        ),
    ]
)
router = Router(catalog, [MockProvider("mock")])

response = await router.complete(
    ModelRequest(
        messages=[Message.user("Summarise the open questions.")], task_type="summary"
    ),
    scope=Scope.system("acme"),
)
print(response.model, response.cost_usd, response.route.candidates)

# as the model gateway of the durable runtime
runtime = Runtime(db, model=router)
```

The [routing examples](https://agncrow.github.io/honeyguide/examples/routing/) show
fallback, budgets, caches, structured output and real providers.

## Learn more

- [Model routing](https://agncrow.github.io/honeyguide/guides/routing/)
- [Model providers](https://agncrow.github.io/honeyguide/guides/real-models/)
- [Tutorial: model routing](https://agncrow.github.io/honeyguide/tutorials/model-routing/)
- [Examples: fallback, policies, budgets, caches, the gateway service](https://agncrow.github.io/honeyguide/examples/routing/)
- [API reference](https://agncrow.github.io/honeyguide/reference/routing/)

## Part of Honeyguide

Honeyguide is an open-source Python framework for reliable AI agents: durable workflows,
safe actions, memory, evaluation and model routing, on one runtime and one execution
journal. It is an early release, and the
[status page](https://agncrow.github.io/honeyguide/status/) says what is available and
the known limits.

| Package | What it holds |
|---|---|
| [`honeyguide`](https://pypi.org/project/honeyguide/) | All of the packages below, and the `honeyguide` command |
| [`honeyguide-core`](https://pypi.org/project/honeyguide-core/) | Graphs, state, agents, tools, steps and the journal's records |
| [`honeyguide-runtime`](https://pypi.org/project/honeyguide-runtime/) | Durable execution, workers, schedules, traces and replay |
| [`honeyguide-actions`](https://pypi.org/project/honeyguide-actions/) | Safe actions: governed writes to systems of record |
| [`honeyguide-context`](https://pypi.org/project/honeyguide-context/) | Memory and retrieval |
| [`honeyguide-routing`](https://pypi.org/project/honeyguide-routing/) | The model router and the provider adapters |
| [`honeyguide-evals`](https://pypi.org/project/honeyguide-evals/) | Eval suites, gates and the pages that show traces |

## Licence

Licensed under either of the MIT licence
([LICENSE-MIT](https://github.com/agncrow/honeyguide/blob/main/LICENSE-MIT)) or the Apache
licence, version 2.0
([LICENSE-APACHE](https://github.com/agncrow/honeyguide/blob/main/LICENSE-APACHE)), at your
option.
