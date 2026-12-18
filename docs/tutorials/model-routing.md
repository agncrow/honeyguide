# Model routing

**Goal:** a router that chooses a model for a call from a catalog, and says why.
**Target time:** 10 minutes.
**You need:** Honeyguide [installed from the repository](../getting-started/installation.md).
The providers in this tutorial are scripted, so it still needs no key.

## A catalog

The catalog is a list of the models you are willing to use, with what they cost and how
good and fast you expect them to be. It is configuration that you own.

```python title="examples/routing/first_route.py"
--8<-- "examples/routing/first_route.py:catalog"
```

## A call

A call says what kind of work it is, and the response says how it was routed:

```python
--8<-- "examples/routing/first_route.py:call"
```

```bash
uv run python examples/routing/first_route.py
```

```text
--8<-- "examples/routing/expected/first_route.txt"
```

## What happened

The router scored the three models for this call and tried them in the order of their
scores. The small model won because it is much cheaper and faster, and the scores show by
how much. A batch call, where speed does not count, would go to the medium model first.

When a model fails, the router tries the next one in that order. The route in the
response says which models were tried and what happened with each.

## On the runtime

`Runtime.open(url, model=router)` makes the router the model gateway of every workflow:
every `ctx.model` call and every agent turn goes through it, and the journal records
which model answered each call and why. A run stays on the model that answered its first
call of a task type, so a deployment in the middle of a run does not change what the run
is made of.

## Next

- [Model providers](../guides/real-models.md) puts a real provider into the catalog.
- [Model routing](../guides/routing.md) covers failures and fallbacks, rules per tenant
  such as data residency, budgets, answers that must fit a schema, cascades, caches and
  measured quality.
- [Multi-agent workflow](multi-agent.md): hand work from one agent to another.
