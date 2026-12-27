# Model routing

A model call looks like a function call and behaves like a dependency on somebody else's
service. It gets rate limited. It is slow on some afternoons. Its price changes, a newer
model is better at one task and worse at another, and one customer's contract says that
its data may not leave the EU. Code that names a model in every call has to change for
each of these.

In Honeyguide a call says what it needs, and the `Router` decides which model serves it.
The router chooses from a catalog that you own, in two stages. Hard rules come first:
what the tenant allows, where data may go, what a model can do, how good it has to be and
what the budget still covers. A score of quality, cost, speed and reliability orders the
models that are left. Around that choice sit fallbacks, cool-downs after rate limits,
circuit breakers, hedging, cascades, rules that answer without a model, two caches and
budgets per tenant and per workflow. Every response says how it was routed.

The router is the model gateway of the runtime: `Runtime(db, model=router)`. It also works
on its own, without a workflow.

The examples on this page are files in `examples/routing`. Their output is recorded and
checked by the test suite. They use a scripted provider, so they need no key and no
network, and the prices and quality figures in them are made up.

## What happens to a call

Every call to `router.complete` goes through the same steps, in this order.

1. **Rules.** The [deterministic rules](#rules) registered for the task type are asked.
   A rule that answers ends the call: no model, no cost.
2. **Cache.** If the request or its task type asks for [caching](#caches) and the tenant
   allows it, a stored answer is served.
3. **Budget.** The tenant's [budget](#budgets) and the budget of the workflow are read. A
   budget that is used up refuses the call.
4. **Hard filters.** Every model in the catalog is checked against the tenant's rules,
   the task type's rules, what the request needs, the quality floor and what is left of
   the budget. A model that fails a check is out, and the reason is kept. No weight
   brings it back.
5. **Order.** The models that are left are ordered by [score](#how-the-order-is-decided),
   or along the ladder of a [cascade](#cascades).
6. **Calls.** The models are tried in that order until one gives an answer that is
   accepted. A model that is cooling down after a rate limit, or whose circuit breaker
   is open, is passed over.
7. **Record.** The cost of every answer that arrived is written to the spend ledger. The
   response gets its route: the models that were tried and how each attempt ended, and
   the models that were ruled out with the reasons.
8. **Store.** An accepted answer is put in the cache when caching applies.

## A first route

### The catalog

```python
--8<-- "examples/routing/first_route.py:catalog"
```

A `ModelSpec` is one model at one provider. Nothing is built in. Prices change and
providers add regions, so the catalog is configuration that you own, written in Python
or in a [file](#configuration-files).

| Field of `ModelSpec` | Default | Meaning |
|---|---|---|
| `id` | required | The name used in requests, pins, quality scores and traces. Yours to choose. |
| `provider` | required | The name of the provider that serves the model, as registered with the router. |
| `api_model` | `id` | The provider's own name for the model. |
| `kind` | `chat` | `chat` or `embedding`. |
| `price` | 0 | `Pricing(input, output, cache_read, cache_write)` in US dollars per million tokens. |
| `quality` | none | The expected pass rate between 0 and 1. Used until there are [measurements](#measured-quality). |
| `latency_ms` | none | The typical time of one call. Used until the router has timed five calls itself. |
| `tier` | 0 | The strength rank that a [cascade](#cascades) climbs. |
| `tools`, `json_output`, `streaming`, `forced_tool_choice` | `True` | What the model can do. |
| `vision` | `False` | Whether the model accepts images. |
| `context_tokens` | 128000 | The context window: input and output together. |
| `max_output_tokens` | none | The most tokens one answer may have. The adapters cap a request's `max_tokens` at it. |
| `regions` | none | The data residency requirements the entry satisfies. An empty list satisfies none. |
| `privacy` | `standard` | `standard`, `no_training` or `zero_retention`: the strongest guarantee your contract gives. |
| `dimensions`, `vector_space` | none | For [embedding models](#embeddings). |
| `options` | none | Settings for the [provider adapter](#providers). |
| `enabled` | `True` | `False` takes the model out of rotation without deleting its entry. |

In token counts and prices, `input` includes the tokens that were read from or written to
a provider's prompt cache. `cache_read` and `cache_write` price those two parts, and both
default to the `input` price.

### The router

```python
--8<-- "examples/routing/first_route.py:router"
```

`MockProvider` is the scripted provider used on this page. [Providers](#providers) shows
the adapters for real APIs. Options of `Router(catalog, providers, ...)`:

| Option | Default | Meaning |
|---|---|---|
| `policy` | `RoutingPolicy()` | How to choose. See [Policy](#policy). Without one, every model is eligible. |
| `quality` | none | The store that evaluation runs write to. See [Measured quality](#measured-quality). |
| `ledger` | in memory | Where spending is recorded. `DbSpendLedger(db)` shares it between workers. |
| `cache` | in memory, 10,000 entries | The store of the exact cache. |
| `semantic_cache` | none | See [Caches](#caches). |
| `rules` | none | See [Rules](#rules). |
| `clock` | the system clock | Pass the runtime's clock in tests. |
| `breaker` | `BreakerConfig()` | When a failing model is taken out of rotation. See [Outages](#outages). |
| `health_window`, `health_seconds` | 50, 300 | What counts as recent for [reliability](#a-single-failure): a model's last 50 calls, and none older than five minutes. |

The catalog, the policy and the providers of a running router can be replaced. The next
call uses the new values: `router.catalog.replace(spec)` changes a price, and
`router.policy = new_policy` changes the rules.

### A call

```python
--8<-- "examples/routing/first_route.py:call"
```

A `ModelRequest` carries the messages and a `task_type`. The task type is the name that
policies, quality scores, rules and checks are attached to, so give each kind of work
its own. The `scope` says which tenant the call is for.

```text
--8<-- "examples/routing/expected/first_route.txt"
```

The response has the answer, the token counts, the cost in US dollars and the `route`:

| Field of `response.route` | Meaning |
|---|---|
| `candidates` | The models that could serve the request, in the order they would be tried. |
| `scores` | The score of each candidate. |
| `filtered` | Every model that was ruled out, with the reason. |
| `attempts` | What happened: one entry per model with `outcome`, `error` and `latency_ms`. |
| `pinned` | The call was bound to one model. See [Pins](#pins). |
| `hedged` | A second model was started because the first was slow. See [Hedging](#hedging). |
| `escalated` | A cascade moved past a model whose answer was not accepted. |
| `cache_hit`, `rule` | The answer came from a cache, or from the rule with this name. |

The outcomes of an attempt are `ok`, `error`, `rate_limited`, `timeout`,
`invalid_output`, `refused`, `circuit_open` and `skipped`.

`usage` and `cost_usd` are totals for the call. When two models were tried and both
answered, the response counts both.

### How the order is decided

```text
score = quality * w_quality + reliability * w_reliability
      - cost * w_cost - latency * w_latency
```

Each term is between 0 and 1.

- **Quality** is the lower bound of the pass rate that evaluation runs measured for this
  model on this task type. Without measurements it is the catalog's `quality`, and
  without that it is the policy's `default_quality`, 0.5.
- **Cost** is the estimated price of this call, divided by the price of the most expensive
  candidate. The estimate uses the size of the request and `max_tokens`, or the task
  type's `expected_output_tokens` (500) when the request sets no limit.
- **Latency** is the model's typical time, divided by that of the slowest candidate. The
  catalog's figure is used until the router has timed five calls, and its own moving
  average after that. A model with no figure counts as average. For a call with
  `latency_class="batch"` the term is left out.
- **Reliability** is the share of the model's recent calls that succeeded.

The default weights are 1.0 for quality, 0.5 for cost, 0.2 for latency and 0.3 for
reliability. A task type sets its own with `TaskPolicy(weights=Weights(...))`. Equal
scores are ordered by price, then by id.

In the output above the small model wins an interactive call by a small margin: it is
weaker, and much cheaper and faster. `explain` shows the decision for a request without
calling a model, and for a batch call the order changes, because speed no longer counts:

```python
--8<-- "examples/routing/first_route.py:explain"
```

`explain` returns the same `RouteInfo` a response carries, without attempts. Use it in
tests of your policy and to answer the question "why did this call go there".

## A model by name

The shortest router has one model, named as `provider:model`:

```python
from honeyguide.routing import Router

router = Router.for_model("anthropic:claude-opus-5-5")
```

`Runtime(db, model="anthropic:claude-opus-5-5")`, `Runtime.open(url, model=...)`,
`agent.run(..., model=...)` and an agent whose `model` is such a name build this router
themselves. A runtime closes the router it built when it is closed.

| Provider | Reaches | Key |
|---|---|---|
| `anthropic` | The Claude API, through the Anthropic SDK. Needs the `anthropic` extra. | Found by the SDK, in `ANTHROPIC_API_KEY` for example. |
| `openai` | OpenAI's API, through the adapter for the OpenAI chat format. | `OPENAI_API_KEY` |

The catalog then holds one entry, whose id is the name itself. The entry has no price,
so a budget in money counts its calls as free, while limits in tokens still apply, and
there is no other model to fall back to. Any other name is refused with an error that
says how to name the model. For prices, fallbacks, policies, another provider or a local
server, build a `ModelCatalog` and a `Router` as above.

A request can name its model the same way. `catalog.resolve("anthropic:claude-opus-5-5")`
finds the entry whose provider is `anthropic` and whose name at the provider is
`claude-opus-5-5`, when exactly one entry matches, and the router routes to it.

## When a model fails

The router tries up to `max_attempts` models for one request, three by default. What it
does after a failure depends on the kind of failure.

| The provider | Attempt outcome | What the router does |
|---|---|---|
| Asks to slow down | `rate_limited` | Sets the model aside for a cool-down and tries the next. |
| Does not answer within `timeout_seconds` (120) | `timeout` | Counts a failure and tries the next. |
| Fails in a way that may pass, such as a server error | `error` | Counts a failure and tries the next. |
| Rejects the account or the key | `error` | Counts a failure and tries the next. |
| Rejects this request | `error` | Tries the next. The provider is up, so nothing is counted against the model. |

```python
--8<-- "examples/routing/when_models_fail.py:rate-limit"
```

```python
--8<-- "examples/routing/when_models_fail.py:fallback"
```

```python
--8<-- "examples/routing/when_models_fail.py:outage"
```

```text
--8<-- "examples/routing/expected/when_models_fail.txt"
```

### Rate limits

A rate limit says nothing bad about a model, so it does not lower its score. The model
is set aside for as long as the provider asks (`retry_after`). When the provider names no
time, the wait starts at one second and doubles with every rate limit in a row, up to one
minute. A model that is cooling down is passed over without a call (`skipped`), and that
does not use up one of the attempts.

### A single failure

A failure lowers the model's reliability, which is `(successes + 1) / (calls + 1)` over
its recent calls. In the output the small model has failed one of three calls, its
reliability is 0.75, and with the default weights that is enough for the medium model to
go first. The router now prefers the model that is working.

Recent means the last 50 calls, and none older than five minutes. The time limit matters
for exactly this case: a model that lost first place gets few calls, so its failure would
never leave a window that only counts calls. After five minutes the failure no longer
counts, the model goes first again, and it is demoted again if it still fails.

### Outages

Each model has a circuit breaker. After five failures in a row the breaker opens, and for
30 seconds the model is not called at all (`circuit_open`). Then one trial call is let
through. If it succeeds the breaker closes, and if it fails the breaker opens for another
30 seconds. `Router(breaker=BreakerConfig(...))` changes the numbers.

In the output both providers are down. The first five calls each try all three models.
The sixth call reaches no provider and fails at once, with the time until the first
trial. After the outage the first call is the trial for the small model. The other two
are `half_open`: their cool-down is over and the next call to each is their trial.

`router.stats()` returns what the router has seen of every model: calls, failures, rate
limits, reliability, average latency, the state of the breaker and the cool-down that is
left. `await router.check_health()` asks every provider whether it is reachable. It is a
report and does not change routing.

### Errors

When no model answers, `complete` raises one of these.

| Error | When | On the runtime |
|---|---|---|
| `NoRouteError` | The hard filters left no model. `filtered` has the reason for each. | The call fails, with no retry. |
| `BudgetExceededError` | A budget is used up, or does not cover this call. | The run stops. See [On the runtime](#on-the-runtime). |
| `ModelsRateLimitedError` | Every eligible model is rate limited. `retry_after` is the shortest wait. | Retried after the wait. |
| `ModelsUnavailableError` | Every model that was tried failed, and at least one failure may pass. | Retried with backoff. |
| `AllModelsFailedError` | Every model that was tried rejected the request. | The call fails, with no retry. |
| `InvalidOutputError` | The answer does not fit the schema, and the policy says to raise. | The call fails, with no retry. |
| `StreamInterruptedError` | A stream failed after its first piece. | Not used: the runtime does not stream. |

The first two are raised before any model is called. The errors that end a chain carry
the `attempts`, so the caller can see what was tried.

## Policy

A `RoutingPolicy` is plain data with three levels: settings per task type, rules per
tenant, and what a single request asks for.

```python
--8<-- "examples/routing/policies.py:catalog"
```

```python
--8<-- "examples/routing/policies.py:policy"
```

The example prints the plan for a number of requests with a small helper around
`explain`:

```python
--8<-- "examples/routing/policies.py:show"
```

```python
--8<-- "examples/routing/policies.py:tasks"
```

```python
--8<-- "examples/routing/policies.py:tenants"
```

```python
--8<-- "examples/routing/policies.py:requirements"
```

```python
--8<-- "examples/routing/policies.py:no-route"
```

```text
--8<-- "examples/routing/expected/policies.txt"
```

### Task settings

| Field of `TaskPolicy` | Default | Meaning |
|---|---|---|
| `weights` | 1.0, 0.5, 0.2, 0.3 | How candidates are scored. |
| `models` | the whole catalog | The only models that may serve the task type. |
| `min_quality` | none | The quality a model needs to be considered. |
| `require_measured` | `False` | Only use models that evaluation runs have measured on this task type. |
| `min_runs` | 1 | How many evaluation runs make a measurement. |
| `max_attempts` | 3 | How many models may be called for one request. |
| `timeout_seconds` | 120 | How long one model may take. |
| `expected_output_tokens` | 500 | The output size assumed for the cost estimate of a call without `max_tokens`. |
| `hedge` | none | See [Hedging](#hedging). |
| `cascade` | none | See [Cascades](#cascades). |
| `cache`, `cache_ttl_seconds` | `off`, 3600 | See [Caches](#caches). |
| `on_invalid_output` | `return` | See [Structured output](#structured-output). |
| `on_refusal` | `return` | See [Refusals](#refusals). |
| `pinned_fallback` | `False` | See [Pins](#pins). |

A field that is left out takes its value from the level above. There are four levels, and
a later one wins: the policy's `default`, the policy's entry for the task type, the
tenant's `default`, and the tenant's entry for the task type. In the example the tenant
`initech` lowers the quality floor for contract reviews to 0.7 and keeps the weights of
the general contract review policy.

### Tenant rules

A `TenantPolicy` applies to every request made for that tenant, whatever the request
asks for. `RoutingPolicy(tenant_default=...)` applies to tenants without an entry.

| Field of `TenantPolicy` | Meaning |
|---|---|
| `data_residency` | The region the tenant's data must stay in. Only models that list the region are used. |
| `privacy` | The weakest privacy guarantee the tenant accepts. |
| `allow_models`, `deny_models` | The only models the tenant may use, and models it may not use. |
| `allow_providers` | The only providers the tenant's data may go to. |
| `budget`, `workflow_budgets` | See [Budgets](#budgets). |
| `allow_cache` | `False` keeps the tenant's answers out of the caches. |
| `default`, `tasks` | Task settings for this tenant. |

A model with no `regions` satisfies no residency requirement. List a region on an entry
only when every call made through that entry is processed inside it.

### What a request needs

The router works out what a request needs from the request itself. A request that offers
tools needs a model that can call tools, a request with a `response_schema` needs
structured output, and a request whose size and output limit do not fit a model's context
window does not go to that model. A request that forces a tool call (`tool_choice` is
`required` or a tool's name) needs a model that accepts that.

`ModelRequirements` adds what the router cannot see: `vision`, `min_context_tokens`,
`data_residency` and `privacy`. The stricter of the request's and the tenant's privacy
level applies, and both residency requirements must be met.

### No route

When the filters leave no model, `complete` raises `NoRouteError`. Its message and its
`filtered` attribute give the reason for every model, as in the last line of the output.
`explain` returns the same information without raising.

## Budgets

A budget is part of a tenant's rules. This policy gives one tenant a budget for the day
and a smaller one for a single workflow:

```python
--8<-- "examples/routing/budgets.py:policy"
```

A `SpendLimit` caps cost, tokens or both within a moving window, one day by default. A
tenant has one `budget` for everything, and `workflow_budgets` per workflow name. The key
`*` applies to every workflow without an entry of its own. On the runtime the workflow
is the name of the graph. Outside it, pass `CallContext(workflow=...)`.

```python
--8<-- "examples/routing/budgets.py:tenant"
```

```python
--8<-- "examples/routing/budgets.py:too-large"
```

```python
--8<-- "examples/routing/budgets.py:workflow"
```

```python
--8<-- "examples/routing/budgets.py:used-up"
```

```text
--8<-- "examples/routing/expected/budgets.txt"
```

Three things happen as a budget runs down.

1. **The router steers.** A model whose estimated cost does not fit what is left is
   filtered out, and a cheaper one answers. That is the third call in the output.
2. **A call that cannot fit is refused.** When no eligible model fits, the call raises
   `CallOverBudgetError` before any model is called.
3. **A used-up budget refuses everything.** Once the spending has reached the limit,
   every call raises `BudgetExceededError` until the window has moved on.

`CallOverBudgetError` is a `BudgetExceededError`, so one `except` covers both. The error
has `limit` (`cost_usd` or `tokens`), `used`, `allowed` and `scope`, which names the
tenant or the workflow.

`await router.spend(tenant_id)` returns the spending per model over the last day, or over
`window_seconds`.

What to know about the accounting:

- **A budget is checked before a call, against an estimate.** The answer can be longer
  than estimated, so spending can end a little over the limit, as the workflow budget in
  the output does. Calls that run at the same time are each checked against the same
  balance, so several of them can overshoot together.
- **Spending is kept per minute.** A window is rounded out to whole minutes.
- **Every answer that arrived is counted**, also one that was not accepted, and also
  when the caller cancels the call afterwards. Answers from a rule or a cache cost
  nothing and are not counted.
- **The default ledger is in memory.** With several workers, use `DbSpendLedger(db)`, so
  that all of them count into the same table. See [On the runtime](#on-the-runtime).

## Structured output and checks

### Structured output

```python
--8<-- "examples/routing/structured.py:schema"
```

A request with a `response_schema` is only sent to models that support structured output.
The adapter asks the provider for JSON that fits the schema, and the router checks every
final answer itself, whatever the provider promises. The checked value is in
`response.parsed`.

```python
--8<-- "examples/routing/structured.py:parsed"
```

An answer that is not JSON, or does not fit the schema, is not accepted. The attempt is
recorded as `invalid_output` and the next model is asked. JSON inside a code fence or
inside a sentence is found and accepted.

```python
--8<-- "examples/routing/structured.py:invalid"
```

The schema check covers the JSON Schema keywords that model output needs: types, `enum`
and `const`, `required`, `properties`, `additionalProperties`, `items`, lengths and
ranges, `pattern`, `anyOf`, `oneOf` and `allOf`, and `$ref` within the schema. A keyword
it does not know, such as `format`, is ignored. The check runs on final answers only. An
answer that asks for a tool call, or that was cut off at the output limit, is passed on
as it is.

### Output checks

A check is a function of your own that decides whether a final answer is good enough. It
runs after the schema check and sees the parsed value.

```python
--8<-- "examples/routing/structured.py:check"
```

A check returns `True` to accept the answer, and `False` or a sentence that says what is
wrong to turn it down. It may be a coroutine. `router.add_check(task_type, function)`
registers one without the decorator.

### Cascades

```python
--8<-- "examples/routing/structured.py:policy"
```

With `cascade=CascadePolicy()` the order is not the score. The models are tried from the
lowest `tier` upwards, cheapest first within a tier, and a stronger model is asked only
when the answer of a weaker one was not accepted. `CascadePolicy(models=(...))` names the
ladder instead. A cascade needs something that can turn an answer down: a schema, a check,
or both.

```python
--8<-- "examples/routing/structured.py:cascade"
```

`route.escalated` says that the cascade moved up, and the cost of the call includes the
answer that was not used. A model that fails in a cascade is a fallback, not an
escalation. Calls that are pinned to a model and streams do not cascade.

### When no answer is accepted

```python
--8<-- "examples/routing/structured.py:nobody"
```

When models answered and no answer was accepted, the last answer comes back as it is.
`parsed` is unset when the answer did not fit the schema. The route shows why each answer
was turned down, and an agent can ask again. With `on_invalid_output="raise"` the call
raises `InvalidOutputError` instead.

### Refusals

A model that declines a request answers with `finish_reason="content_filter"`. By default
that answer is returned, because a refusal is an answer. With `on_refusal="fallback"` the
next model is asked, and the attempt is recorded as `refused`.

```python
--8<-- "examples/routing/structured.py:refusal"
```

```text
--8<-- "examples/routing/expected/structured.txt"
```

An [agent](agents.md#when-the-model-declines-or-is-cut-off) that receives a refusal ends
its loop instead of asking again.

## Rules and caches

```python
--8<-- "examples/routing/rules_and_caches.py:router"
```

```python
--8<-- "examples/routing/rules_and_caches.py:policy"
```

### Rules

Some requests have an answer that plain code can give. A rule answers those before any
model is chosen. It costs nothing and always gives the same answer.

```python
--8<-- "examples/routing/rules_and_caches.py:rule"
```

A rule gets the request and returns the answer as text, as structured data or as a whole
`ModelResponse`, or `None` to let a model answer. Rules are asked in the order they were
registered, and `task_type` limits a rule to one or several task types. An answer from a
rule has `route.rule` set, no model and no cost. A rule whose answer does not fit the
request's schema is a programming error and raises `ConfigurationError`. A request that
names its model skips the rules.

### Caches

The **exact cache** serves a stored answer for a request that is identical to an earlier
one: the same messages, tools, schema, parameters, task type and pinned model. `metadata`
is not part of the comparison. A request asks for it with `cache="exact"`, or its task
type does with `TaskPolicy(cache="exact")`.

```python
--8<-- "examples/routing/rules_and_caches.py:exact"
```

```python
--8<-- "examples/routing/rules_and_caches.py:task"
```

The **semantic cache** serves a stored answer for a request whose wording is close to an
earlier one. It needs an embedder, and it is off unless you pass one:
`SemanticCache(embedder, threshold=0.95)`. The threshold is the cosine similarity two
wordings need. Set it by looking at real pairs with your embedder: too low, and different
questions share an answer. The example uses 0.8 with the embedder that compares wording.

```python
--8<-- "examples/routing/rules_and_caches.py:semantic"
```

```text
--8<-- "examples/routing/expected/rules_and_caches.txt"
```

What to know about both caches:

- **Entries are kept per tenant.** One tenant is never served another tenant's answer.
  The semantic cache also keeps the accounts of a tenant apart (`scope.account_id`).
- **Only the wording may differ.** The semantic cache compares the conversation text of
  requests whose system prompt, data blocks, schema and parameters are identical. An
  answer written from one account's retrieved data is not served for another's.
- **Requests with tools are never served from the semantic cache.** A similar question
  can need a different action.
- **Only good answers are stored**: accepted answers that ended normally or with a tool
  call. A refusal or a cut-off answer is not.
- **A hit costs nothing.** It has zero usage and `route.cache_hit` set, and it is served
  before the budget is looked at.
- **An entry lives for `cache_ttl_seconds`**, one hour by default.
- **The semantic cache calls the embedder**: once for a lookup, and once more when a new
  answer is stored.
- **Both caches are in memory, per process.** `Router(cache=...)` takes any object with
  the three methods of `ResponseCache`, if you want to share the exact cache.

## Speed

```python
--8<-- "examples/routing/speed.py:policy"
```

### Timeouts

```python
--8<-- "examples/routing/speed.py:timeout"
```

A model that has not answered after `timeout_seconds` is given up on. The attempt is
recorded as `timeout`, counts as a failure, and the next model is asked.

### Hedging

Waiting for a timeout is slow. With a `HedgePolicy`, the router starts a second model
when the first has not answered after `delay_ms`, and takes whichever accepted answer
arrives first.

```python
--8<-- "examples/routing/speed.py:hedge"
```

| Field of `HedgePolicy` | Default | Meaning |
|---|---|---|
| `delay_ms` | 1500 | How long to wait for the first model before the second is started. |
| `adaptive`, `factor` | `False`, 2.0 | Use `factor` times the first model's measured average instead, once five calls were timed. |
| `same_provider` | `False` | Allow the second model to be at the same provider as the first. |

The second model is the next candidate at another provider, because a hedge is most
useful against a slow provider. The call that lost is cancelled and recorded as
`skipped`, and it does not count against the model. Only interactive calls are hedged. A
batch call, a pinned call and a cascade wait for the timeout instead:

```python
--8<-- "examples/routing/speed.py:batch"
```

A hedge buys speed with money. The provider may still bill the cancelled call, and
because its answer never arrived, the router cannot count it: such a call is not in the
spend ledger.

### Measured latency

```python
--8<-- "examples/routing/speed.py:measured"
```

```text
--8<-- "examples/routing/expected/speed.txt"
```

The router times every successful call and keeps a moving average per model. After five
timed calls the average replaces the catalog's figure. In the output the quick model has
become slow, and after five calls it loses first place for interactive calls and keeps it
for batch calls, where speed does not count.

Timeouts and the hedge delay are real time, whatever clock the router was given.

## Measured quality

A catalog's `quality` is a guess. Evaluation runs replace it with a measurement per model
and task type, on your own cases.

```python
--8<-- "examples/routing/quality.py:catalog"
```

```python
--8<-- "examples/routing/quality.py:router"
```

The router reads from a `QualityStore`. `InMemoryQualityStore` is for one process and for
tests, and `DbQualityStore(db)` keeps the scores in the database for every worker.

```python
--8<-- "examples/routing/quality.py:record"
```

```python
--8<-- "examples/routing/quality.py:measured"
```

```python
--8<-- "examples/routing/quality.py:tenant"
```

```text
--8<-- "examples/routing/expected/quality.txt"
```

- **The score is the lower bound, not the pass rate.** The router uses the lower end of
  the 95% Wilson interval. 188 of 200 passes count as 0.90. Five of five would count as
  0.57, so a few lucky runs do not outrank many solid ones.
- **Few runs are no measurement.** With `min_runs=20`, the five runs of the large model
  do not count, and the model keeps its catalog figure.
- **`min_quality` is a floor.** A model below it is not used for the task type, however
  cheap it is. Before the eval run the floor is applied to the catalog's guess, and
  afterwards to the measurement.
- **`require_measured` trusts no guess.** Only models that were measured on the task
  type are used. A new task type has no route until it has been evaluated.
- **Scores can be per tenant.** A score recorded with a `tenant_id` counts for that
  tenant only, on top of the scores recorded for everyone.
- **Scores are kept in memory for 30 seconds** (`quality_ttl_seconds`).
  `router.refresh_quality()` makes the next call read them again.
  `quality_window_seconds` limits the measurements to a recent period. When the store
  cannot be read, the router keeps the scores it has.

The scores in this example are recorded by hand, with `QualityStore.record`. The
evaluation package writes them from the results of eval suites: `record_quality` and
`compare_models` in Python, and `honeyguide eval record` on the command line. The
[evaluation guide](evals.md#measured-quality-for-model-routing) shows a model that a
floor kept from a task until an eval run had measured it.

## On the runtime

```python
--8<-- "examples/routing/on_the_runtime.py:runtime"
```

`Runtime(db, model=router)` sends every `ctx.model` call and every agent turn through the
router. `migrations=[ROUTING_MIGRATIONS]` adds the spend table to `runtime.migrate()`.
With `DbSpendLedger` and `DbQualityStore`, all workers share one account of spending and
one set of scores.

```python
--8<-- "examples/routing/on_the_runtime.py:workflow"
```

Each model call is one journaled call. The journal has the request and the response with
its route, so the [trace](workflows.md#traces) of a run shows which model answered every
call and why. A resumed run does not call the model again for a call that completed, and
the spend ledger counts it once.

### Pins

```python
--8<-- "examples/routing/on_the_runtime.py:pin"
```

A run stays on the model that answered its first call of a task type. The runtime keeps
that choice as a pin (`model:<task type>`) and sends it with every later call of the run.
A run that waits three days for a person, resumes after a crash or is picked up by a
worker with a newer policy is still made of one model per task type. In the output, an
eval run changes the scores while the first run waits. The first run finishes on the
small model, and a run that starts afterwards uses the large one.

- **A pinned call is tried on its model only.** If that model cannot serve the call, the
  call fails instead of changing models. `TaskPolicy(pinned_fallback=True)` allows other
  models as a fallback.
- **A pin skips the quality floor and nothing else.** The tenant's rules, the request's
  needs and the budget still apply.
- **A pinned call is not hedged and does not cascade.** In a run, the first call of a
  task type cascades. The model whose answer was accepted becomes the pin, and later
  calls of that task type go straight to it.
- **`RuntimeSettings(pin_models=False)` turns pinning off.** Every call is then routed
  afresh.
- **A request can name its model** with `ModelRequest(model="...")`. That is a pin for
  one call. It wins over the pin of the run.

### Budgets and waits

```python
--8<-- "examples/routing/on_the_runtime.py:budget"
```

```python
--8<-- "examples/routing/on_the_runtime.py:rate-limit"
```

```text
--8<-- "examples/routing/expected/on_the_runtime.txt"
```

- **A tenant that is out of budget stops the run.** `BudgetExceededError` from the
  router ends the run as `stopped`, like any other [budget](agents.md#budgets), with the
  state it had. It is not a failure, and nothing is retried.
- **A long rate limit pauses the run.** When every model is rate limited, the runtime
  waits for the time the router names. A wait of more than two seconds
  (`inline_wait_seconds`) pauses the run in the database and frees the worker. A worker
  picks the run up again when the wait is over.
- **Passing failures are retried.** `ModelsUnavailableError` is retried with backoff,
  three attempts by default (`model_retry`). Each retry runs the whole chain again.
- **`NoRouteError`, `AllModelsFailedError` and `InvalidOutputError` are final.** The
  node gets a `CallFailedError` whose `error_type` names the error. The run fails, unless
  the node catches it and goes another way.
- **Mind the two timeouts.** The runtime gives one model call 400 seconds
  (`model_timeout`), fallbacks included. The router's worst case is `timeout_seconds`
  times `max_attempts`, 360 seconds with the defaults. If you raise one of the router's
  two settings, raise the runtime's as well.

## Streaming and embeddings

```python
--8<-- "examples/routing/streaming_and_embeddings.py:catalog"
```

### Streaming

`router.stream` yields the answer in pieces. The last piece has `done=True` and the whole
response, with usage, cost and route.

```python
--8<-- "examples/routing/streaming_and_embeddings.py:stream"
```

A stream falls back to another model only until its first piece has arrived. After that
the caller has seen part of an answer, so a failure raises `StreamInterruptedError`
instead of starting over with another model. An answer that breaks off without a finish
reason is a failure too, not a short answer.

```python
--8<-- "examples/routing/streaming_and_embeddings.py:stream-fallback"
```

Rules, caches, budgets and filters apply to a stream as they do to `complete`. Streams
are not hedged and do not cascade, and `timeout_seconds` limits the wait for the first
piece. The finished answer is checked against the schema and the output checks, and the
verdict is in the route. A stream that fails or is abandoned half way is not in the spend
ledger, because its token counts never arrived.

The runtime does not stream: a node gets the whole answer from `ctx.model`. Streaming is
for code that calls the router directly, for example a chat endpoint.

### Embeddings

```python
--8<-- "examples/routing/streaming_and_embeddings.py:embed"
```

Embedding models are catalog entries with `kind="embedding"` and their `dimensions`.
Vectors from different models cannot be compared, so the router never mixes them:

- It falls back only to an entry with the same `vector_space`. Give two entries the same
  value when they are the same weights at two providers. Without a value, an entry is a
  space of its own.
- When the eligible models span more than one space, it refuses to choose. Name the model
  in the request, or limit the `embedding` task type to one space with
  `TaskPolicy(models=...)`.

Tenant rules, budgets and the spend ledger apply to embeddings as well. `GatewayEmbedder`
turns the router into the embedder of [memory](memory.md#keyword-and-vector-search):

```python
--8<-- "examples/routing/streaming_and_embeddings.py:embedder"
```

```text
--8<-- "examples/routing/expected/streaming_and_embeddings.txt"
```

## Providers

A provider adapter translates a request into one API's format and the answer back. Two
adapters for real APIs ship with the package, next to the scripted one.

!!! note "How the adapters are tested"
    On every commit the adapters for Claude and for OpenAI-compatible servers are tested
    against recorded HTTP exchanges, through the real client libraries. The one for Claude
    also runs against the live Claude API every night. The other has not been run against a
    live service in this project's CI. Try your set-up with a few calls before you rely on
    it.

### Claude

`AnthropicProvider` talks to the Claude API through the official `anthropic` package,
which the `anthropic` extra installs. `uv sync` in the repository has it; in a project of
your own, install the extra
([Installation](../getting-started/installation.md#extras)):

```bash
pip install "honeyguide[anthropic]"
```

```python
--8<-- "examples/routing/real_providers.py:code"
```

Without `api_key`, the SDK finds the credentials itself, for example in the
`ANTHROPIC_API_KEY` environment variable. To reach Claude on a cloud platform, build that
platform's async client from the `anthropic` package and pass it as `client=`.

What the adapter does:

- **Every call is streamed underneath**, also `complete`, so a long answer does not run
  into an HTTP timeout. The SDK's own retries are off, because the router decides what to
  try next.
- **`temperature` and `seed` are not sent.** The current API version does not accept
  sampling parameters.
- **A `response_schema` is sent as a structured output format.**
- **Prompt caching is on.** A cache write costs more than plain input and a cache read
  much less, so it pays off for agent loops and repeated prompts. Turn it off with
  `AnthropicProvider(prompt_caching=False)` or, for one model, with
  `options={"prompt_caching": False}`. Give the entry its `cache_read` and `cache_write`
  prices so that costs are right.
- **Reasoning blocks are kept** in `ModelResponse.native` and sent back unchanged on the
  next turn of the same conversation, which is what the API expects.
- **A declined request** comes back with `finish_reason="content_filter"` and no content.
- **An answer that was cut off** at the output limit comes back with
  `finish_reason="length"` and without tool calls, because the last one may be incomplete.
- **Tool inputs arrive as they are written** when the adapter builds its own client. The
  API then does not check a tool's input against the tool's schema: whoever runs the tool
  has to, as the [agent loop](agents.md) does. `AnthropicProvider(eager_tool_input=False)`
  turns this off, and it is off by default for a client you pass in, since not every
  platform accepts the field.
- **There are no embeddings.** The Claude API has no embeddings endpoint, so embedding
  models need another provider.

Settings in a model's `options`:

| Option | Meaning |
|---|---|
| `effort` | The model's effort level, for example `"low"` or `"high"`. |
| `thinking` | The thinking configuration, as the API takes it. |
| `refusal_fallbacks` | `"default"` or a list of model names. When the model declines a request, the API runs it on another model in the same call. |
| `inference_geo` | Where inference must run, as the API takes it. |
| `prompt_caching`, `eager_tool_input` | `False` turns the feature off for this model. |
| `max_tokens` | The output limit when a request sets none. Without it the limit is the entry's `max_output_tokens`, or 16,000 when the entry has none. |

The example entry turns `refusal_fallbacks` on. With it, an answer may have been written
by another model than the one the router chose. It is still recorded under the entry you
routed to, and a log line at INFO level on the logger `honeyguide.routing` names the
model that wrote it. Two things follow for the accounting:

- The tokens of every attempt are added up and priced at this entry's rates, while the
  API bills each attempt at the rates of the model that ran it. The cost of such a call
  is an estimate.
- The tokens of a declined request are counted in full. The API does not bill every
  declined request, so spending can read a little high after one.

`forced_tool_choice=False` on the entry tells the router that the model rejects a forced
tool call, so such requests go elsewhere.

`await provider.model_spec("claude-opus-5-5", price=Pricing(input=4.0, output=20.0))`
builds an entry from what the API reports about a model: the context window, the output
limit, and whether the model takes images and structured output. The API does not publish
prices, so you pass them, and the entry gets `forced_tool_choice=False` unless you say
otherwise.

### OpenAI-compatible servers

`OpenAICompatibleProvider` talks to a server that implements `/chat/completions` and
`/embeddings` in the OpenAI format. Many hosted APIs and self-hosted model servers do.

| Option | Default | Meaning |
|---|---|---|
| `base_url` | required | The address of the API, up to and including the version path. |
| `api_key`, `api_key_env` | none | The key, or the name of the environment variable that holds it. |
| `headers` | none | Extra headers for every request. |
| `timeout` | 120 | The HTTP timeout in seconds. |
| `max_tokens_param` | `max_tokens` | The name of the output limit. Some servers only take `max_completion_tokens`. |
| `structured_output` | `json_schema` | How a schema is requested: `json_schema` (the server enforces it), `json_object` (JSON mode, schema in the prompt) or `prompt` (schema in the prompt only). |
| `stream_usage` | `True` | Ask for token counts at the end of a stream. Turn it off for servers that reject the field. |

A model's `options` may hold `extra_body`, a table merged into every chat request for
that model, and `send_dimensions=True` for embedding models that can shorten their
vectors.

### The scripted provider

`MockProvider` serves any model of the catalog that names it. What it answers, how long
it takes and when it fails are scripted, which is what the examples on this page do.

| Method | What it scripts |
|---|---|
| `reply(model, *answers)` | The next answers of a model: text, a JSON value or a whole `ModelResponse`. |
| `on(model, function)` | Every answer of a model, computed from the request. |
| `fail(model, error, times=1)` | The next calls fail. `times=None` means until `recover()`. |
| `latency(model, ms)` | How long a call takes, on the clock the provider was given. |
| `hold(model)`, `release(model)` | A model that hangs until it is released. |
| `interrupt_stream(model, after_chunks=, error=)` | A stream that breaks half way. |

A model with nothing scripted answers with a short text that names the model, or with the
smallest JSON value that fits the request's schema. `provider.calls` records every call.
With `catalog_latency=True` a call takes as long as the model's catalog entry says.
`honeyguide.routing.testing.mock_router` builds a router over one scripted provider in
one line, and the pytest fixture `routing_db` is a test database with the routing tables.
[Testing model routing](testing.md#testing-model-routing) shows both in tests of a
workflow.

### Your own adapter

An adapter is a subclass of `BaseProvider` with one method.

```python
--8<-- "examples/routing/real_providers.py:own"
```

```python
--8<-- "examples/routing/real_providers.py:own-call"
```

The adapter returns the content, the tool calls, the finish reason and the token counts.
The router fills in the model, the provider, the cost and the route. Failures are
reported with four exception types, and that is how the router knows what to do next:
`RateLimitedError` (with `retry_after` when the provider names a wait), `TimeoutError`,
`TransientError` for a failure that may pass, and `PermanentError` for a request the
provider would reject again. Use `ProviderAccessError` when the provider rejects the
account or the key.

`BaseProvider` supplies the rest: its `stream` delivers the complete answer as one piece,
its `embed` refuses, and `health` and `aclose` do nothing. Override the ones your API
supports.

## Configuration files

`gateway_from_config` builds the gateway from a table, or from a `.toml`, `.json` or
`.yaml` file. YAML needs the `yaml` extra.

```toml
--8<-- "examples/routing/production.toml"
```

```python
--8<-- "examples/routing/real_providers.py:config"
```

```python
--8<-- "examples/routing/real_providers.py:plan"
```

```text
--8<-- "examples/routing/expected/real_providers.txt"
```

| Section | Holds |
|---|---|
| `providers` | One table per provider name, with a `type` and the adapter's options. The types are `anthropic`, `openai_compatible`, `mock`, and `module:Class` for an adapter of your own. |
| `models` | The catalog: a list of `ModelSpec` tables. |
| `policy` | A `RoutingPolicy` table: `default`, `tasks`, `tenants`, `tenant_default`. |
| `breaker` | The fields of `BreakerConfig`, such as `failure_threshold` and `cooldown_seconds`. |
| `health` | What counts as recent for reliability: `window` (calls) and `seconds`. |
| `cache` | `max_entries` of the exact cache. |
| `gateway` | `mode`, which is `in_process` or `remote`. See [The gateway service](#the-gateway-service). |

A key is named by environment variable, in `api_key_env`. A key that is written into the
configuration is refused. An unknown section or setting is an error that names it.

`gateway_from_config(config, db=db)` records spending in the database and reads quality
scores from it. The tables for both are created by `runtime.migrate()` when the runtime
was built with `migrations=[ROUTING_MIGRATIONS]`. `providers=`, `quality=`, `ledger=` and
`semantic_cache=` pass objects built in code, and `env=` replaces the process environment
when keys are read.

## The gateway service

One router in every worker is the simple set-up, and it is the default. Its cool-downs,
circuit breakers and caches are then per process: each worker learns about a rate limit
by running into it. When that matters, or when workers should not hold provider keys,
run one gateway as a service and point the workers at it.

```toml
--8<-- "examples/routing/gateway.toml"
```

```python
--8<-- "examples/routing/gateway_service.py:in-process"
```

```python
--8<-- "examples/routing/gateway_service.py:service"
```

`gateway_app` returns an ASGI application with no dependencies beyond the package. Serve
it with an ASGI server of your choice. With uvicorn, a module that builds `app` as above
is started like this:

```bash
uvicorn my_gateway:app --port 8080
```

A worker uses `RemoteGateway`, or gets one from its own configuration:

```python
--8<-- "examples/routing/gateway_service.py:worker"
```

`RemoteGateway` is a model gateway like the router, so `Runtime(db, model=remote)` works
the same, and the workflow code does not change. In the example the client talks to the
application without a network:

```python
--8<-- "examples/routing/gateway_service.py:remote"
```

Errors cross the service as the same exception types, so retries, paused runs and
stopped runs behave as they do in-process:

```python
--8<-- "examples/routing/gateway_service.py:errors"
```

```python
--8<-- "examples/routing/gateway_service.py:stream"
```

```python
--8<-- "examples/routing/gateway_service.py:health"
```

```text
--8<-- "examples/routing/expected/gateway_service.txt"
```

| Route | Does |
|---|---|
| `POST /v1/complete` | Answers a request. |
| `POST /v1/stream` | Answers a request as server-sent events. |
| `POST /v1/embed` | Returns vectors. |
| `GET /v1/health` | Says that the service is up. A caller with a key also gets a report per provider, where `None` means that the provider answered. |

What to know before you run it:

- **Callers send a bearer token.** `gateway_app(router, api_keys=[...])` takes the keys
  it accepts, and refuses to start without one unless you pass `allow_anonymous=True`.
- **The service believes the scope a caller sends.** A caller that holds a key can make
  calls for any tenant. Give keys only to your own workers, and keep the service off
  the public network.
- **The pin of a run travels with the call**, so a run stays on its model through the
  service as well.
- **A caller that closes the connection stops its call.** When a run is cancelled or a
  step times out, the model does not go on writing an answer that nobody reads.
- **The service is written in Python.** A gateway service in Go, for deployments with
  many workers, is planned and is not available.

## Limits

- **Health is per process.** Cool-downs, circuit breakers, reliability and measured
  latency live in the router object. Workers with a router each learn them separately.
  The [gateway service](#the-gateway-service) is the way to share them.
- **The caches are in memory.** They are lost on a restart and not shared.
- **Budgets can overshoot.** They are checked before a call against an estimate, and
  calls that run at the same time do not see each other's spending.
- **A cancelled hedge may be billed** by the provider without appearing in the ledger,
  and so may a stream that was abandoned.
- **Costs are computed from your catalog.** The router multiplies token counts by the
  prices you configured. It does not read a provider's bill.
- **Token counts are estimated when a provider reports none**, at four characters per
  token. The same estimate sizes a request before it is sent.
- **Images are not part of a request yet.** `vision` filters models, and a message
  carries text and data blocks only.
- **The adapters for real APIs are tested against recorded HTTP exchanges.** Only the one
  for Claude also runs against the live service, every night.
- **Quality scores count attempts of eval suites.** Nothing measures quality on live
  traffic. The scores are as good as the suites behind them, and a new task type has no
  measurement until a suite has been run for it.
- **The runtime does not stream.** A node receives a complete answer.
