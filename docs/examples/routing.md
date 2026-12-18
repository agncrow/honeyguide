# Routing examples

Run the commands from the repository root after
[installing Honeyguide](../getting-started/installation.md#install). None of them needs a
database server or an API key, except `real_model.py --live`, which calls a real model.

These scripts send model calls through the router. The providers in them are scripted, so
the scripts decide what each model answers and when it fails. The
[routing guide](../guides/routing.md) explains each behaviour they show.

| Example | What it shows |
|---|---|
| [`first_route.py`](#a-first-route) | A catalog, a router, one call, and how the order of the models is decided. |
| [`when_models_fail.py`](#when-models-fail) | A rate limit, a single failure and an outage of every provider, and what the router does in each. |
| [`policies.py`](#policies) | Task settings, tenant rules such as data residency, what a request needs, and the reason for every model that is ruled out. |
| [`budgets.py`](#budgets) | A budget per tenant and per workflow: steering towards cheaper models, refusing a call, and a new window. |
| [`structured.py`](#structured-output-checks-and-cascades) | Answers held to a JSON Schema and to a check, a cascade that asks a small model first, and a model that declines. |
| [`rules_and_caches.py`](#rules-and-caches) | A rule that answers without a model, the exact cache and the semantic cache. |
| [`speed.py`](#speed) | A timeout, a hedged call, and a model that loses its place after it became slow. |
| [`quality.py`](#measured-quality) | Pass rates from evaluation runs as a score and as a floor, with few runs, and per tenant. |
| [`on_the_runtime.py`](#routing-on-the-runtime) | The router as the runtime's gateway: a run that stays on its model, a tenant out of budget, and a rate limit that pauses the run. |
| [`streaming_and_embeddings.py`](#streaming-and-embeddings) | A streamed answer, a stream that breaks, and embedding models that share a vector space. |
| [`real_providers.py`](#real-providers) | A gateway built from a configuration file with the Claude adapter and an OpenAI-compatible server, and an adapter of your own. |
| [`real_model.py`](#a-real-model) | A run against Claude or a server that speaks the OpenAI chat format. Without `--live` it only prints its plan. |
| [`gateway_service.py`](#the-gateway-service) | The gateway behind HTTP, a client that raises the same errors, and a worker configured for remote mode. |

## A first route

```bash
uv run python examples/routing/first_route.py
```

??? example "Source"

    ```python
    --8<-- "examples/routing/first_route.py"
    ```

```text
--8<-- "examples/routing/expected/first_route.txt"
```

## When models fail

```bash
uv run python examples/routing/when_models_fail.py
```

??? example "Source"

    ```python
    --8<-- "examples/routing/when_models_fail.py"
    ```

```text
--8<-- "examples/routing/expected/when_models_fail.txt"
```

## Policies

```bash
uv run python examples/routing/policies.py
```

??? example "Source"

    ```python
    --8<-- "examples/routing/policies.py"
    ```

```text
--8<-- "examples/routing/expected/policies.txt"
```

## Budgets

```bash
uv run python examples/routing/budgets.py
```

??? example "Source"

    ```python
    --8<-- "examples/routing/budgets.py"
    ```

```text
--8<-- "examples/routing/expected/budgets.txt"
```

## Structured output, checks and cascades

```bash
uv run python examples/routing/structured.py
```

??? example "Source"

    ```python
    --8<-- "examples/routing/structured.py"
    ```

```text
--8<-- "examples/routing/expected/structured.txt"
```

## Rules and caches

```bash
uv run python examples/routing/rules_and_caches.py
```

??? example "Source"

    ```python
    --8<-- "examples/routing/rules_and_caches.py"
    ```

```text
--8<-- "examples/routing/expected/rules_and_caches.txt"
```

## Speed

It takes a little over half a second, because timeouts and the hedge delay are real time.

```bash
uv run python examples/routing/speed.py
```

??? example "Source"

    ```python
    --8<-- "examples/routing/speed.py"
    ```

```text
--8<-- "examples/routing/expected/speed.txt"
```

## Measured quality

```bash
uv run python examples/routing/quality.py
```

??? example "Source"

    ```python
    --8<-- "examples/routing/quality.py"
    ```

```text
--8<-- "examples/routing/expected/quality.txt"
```

## Routing on the runtime

```bash
uv run python examples/routing/on_the_runtime.py
```

??? example "Source"

    ```python
    --8<-- "examples/routing/on_the_runtime.py"
    ```

```text
--8<-- "examples/routing/expected/on_the_runtime.txt"
```

## Streaming and embeddings

```bash
uv run python examples/routing/streaming_and_embeddings.py
```

??? example "Source"

    ```python
    --8<-- "examples/routing/streaming_and_embeddings.py"
    ```

```text
--8<-- "examples/routing/expected/streaming_and_embeddings.txt"
```

## Real providers

It makes no network call: building a provider only stores its settings.

```bash
uv run python examples/routing/real_providers.py
```

??? example "Source"

    ```python
    --8<-- "examples/routing/real_providers.py"
    ```

??? example "Configuration: production.toml"

    ```toml
    --8<-- "examples/routing/production.toml"
    ```

```text
--8<-- "examples/routing/expected/real_providers.txt"
```

## A real model

```bash
uv run python examples/routing/real_model.py
```

??? example "Source"

    ```python
    --8<-- "examples/routing/real_model.py"
    ```

```text
--8<-- "examples/routing/expected/real_model.txt"
```

The recorded output is the plan, because the test suite cannot reach a model. With
`--live` the script calls the model, which needs a key or a running server.
[Model providers](../guides/real-models.md) says what to set and what each failure looks like.

## The gateway service

The client talks to the service inside the script, without a network.

```bash
uv run python examples/routing/gateway_service.py
```

??? example "Source"

    ```python
    --8<-- "examples/routing/gateway_service.py"
    ```

??? example "Configuration: gateway.toml"

    ```toml
    --8<-- "examples/routing/gateway.toml"
    ```

```text
--8<-- "examples/routing/expected/gateway_service.txt"
```
