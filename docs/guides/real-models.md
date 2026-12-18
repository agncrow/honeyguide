# Real models

The examples in this documentation use scripted models, so they run without a key and
print the same thing every time. This page connects a workflow to a real model: Claude
through the official SDK, or any server that speaks the OpenAI chat format, including a
model server on your own machine.

!!! warning "How the adapters are tested"
    The adapters for Claude and for OpenAI-compatible servers are tested against recorded
    HTTP exchanges, through the real client libraries. They are not run against the live
    services in this project's CI. Try your set-up with a few calls before you rely on
    it.

## A model by name

The shortest set-up names the model as `provider:model`, for one agent or for a whole
runtime:

```python
result = triager.run_sync(ticket, model="anthropic:claude-opus-5-5")

runtime = await Runtime.open("postgresql://...", model="anthropic:claude-opus-5-5")
```

`anthropic:<model>` needs the `anthropic` extra and a key that the SDK finds, in
`ANTHROPIC_API_KEY` for example. `openai:<model>` calls OpenAI's API with the key in
`OPENAI_API_KEY`. The router a name builds has that one model, no prices and no
fallback; [A model by name](routing.md#a-model-by-name) has the details. The rest of this
page builds the router itself, which you need for prices, a local server or more than one
model.

## One model from the environment

For real models, the model gateway of the runtime is the router. A router has a catalog of
models and one adapter per provider. This one has a single model, chosen by what the
environment holds:

```python title="examples/routing/real_model.py"
--8<-- "examples/routing/real_model.py:router"
```

The workflow does not change. The router is passed to the runtime:

```python
--8<-- "examples/routing/real_model.py:run"
```

Without `--live` the script sends nothing. It builds the router and prints where the
agent's call would go:

```bash
uv run python examples/routing/real_model.py
```

```text
--8<-- "examples/routing/expected/real_model.txt"
```

With `--live` it calls the model, and a run costs what your provider charges for one short
question.

=== "Claude"

    ```bash
    export ANTHROPIC_API_KEY=...
    uv run python examples/routing/real_model.py --live
    ```

    The adapter needs the `anthropic` package. `uv sync` in the repository installs it.
    In a project of your own, install the extra: `pip install "honeyguide[anthropic]"`.

=== "An OpenAI-compatible server"

    ```bash
    export MODEL_BASE_URL=https://api.example.com/v1
    export MODEL_NAME=the-name-the-server-uses
    export MODEL_API_KEY=...
    uv run python examples/routing/real_model.py --live
    ```

    `base_url` goes up to and including the version path. The adapter adds
    `/chat/completions`.

=== "A model on your machine"

    ```bash
    export MODEL_BASE_URL=http://localhost:8000/v1
    export MODEL_NAME=the-name-the-server-uses
    uv run python examples/routing/real_model.py --live
    ```

    A local model server that implements the OpenAI chat format needs no key. Without
    `MODEL_API_KEY` no `Authorization` header is sent.

## Keys

- **`AnthropicProvider()`** without `api_key` lets the SDK find the credentials itself,
  for example in the `ANTHROPIC_API_KEY` environment variable.
- **`OpenAICompatibleProvider(api_key_env="NAME")`** reads the key from that variable at
  each call. When the variable is not set, the adapter raises `ProviderAccessError`,
  which names the variable, and the router treats it like a wrong key.
- **In a configuration file**, a key is named by its environment variable, in
  `api_key_env`. A key that is written into the file is refused. The
  [routing guide](routing.md#configuration-files) shows a whole file.
- **With the gateway service**, the provider keys live in the service only, and the
  workers hold a key for the service. See [the gateway service](routing.md#the-gateway-service).

## When a call fails

What a run does depends on the kind of failure. These are the outcomes for one model,
tried while this page was written: against a stand-in OpenAI-compatible server, and
against the Claude API without a key and with a wrong one:

| Failure | What the router reports | What the run does |
|---|---|---|
| The server cannot be reached | `ModelsUnavailableError`: "provider 'server' is unreachable: ConnectError" | The runtime tries the call three times with a growing pause. A pause of more than two seconds parks the run in between. After the third failure the run fails. |
| The key is wrong (HTTP 401) | `AllModelsFailedError`: "provider 'server' answered 401: ..." with the provider's message | Fails at once. A wrong key does not get better by trying again. |
| The model or the path does not exist (HTTP 404) | `AllModelsFailedError` with the provider's answer | Fails at once. |
| Every model is rate limited | `ModelsRateLimitedError`, with the shortest wait | Waits for that time and tries again. A wait of more than two seconds parks the run. |
| No key for Claude | `ModelsUnavailableError` with the SDK's "Could not resolve authentication method" | Tried three times like an unreachable server, then fails. |
| A wrong key for Claude | `AllModelsFailedError`: "provider 'anthropic' answered 401: ... invalid x-api-key" | Fails at once. |

With several models in the catalog, the router first falls back to the next model, and
the run only sees a failure when every model failed. The error and every attempt are in
the run's trace. After you have fixed the cause, `honeyguide runs retry <run id>` puts a
failed run back in the queue, and it continues from its last checkpoint.

The pauses and the number of attempts are `RuntimeSettings.model_retry`: three attempts,
starting at one second. [Model routing](routing.md#when-a-model-fails) describes the
router's side: cool-downs, circuit breakers and what counts as a passing failure.

## Streaming

The runtime does not stream. A node gets the whole answer from `ctx.model`, and an agent
gets each turn whole. Streaming is for code that calls the router directly, for example a
chat endpoint: `router.stream(request, scope=...)` yields the answer in pieces. A stream
falls back to another model only until its first piece has arrived.

The Claude adapter streams every call underneath, also a call that returns the whole
answer, so that a long answer does not run into an HTTP timeout.

## Costs

The router computes the cost of a call from the token counts and the prices in your
catalog, in dollars per million tokens. It does not read the provider's bill, so check
the prices against the provider's price list. Budgets and the spend ledger use the same
numbers. A model call whose answer had not reached the journal when a worker died is made
again, and the provider may bill both.

## Before you rely on a set-up

1. Run a few calls with `--live`, or with a small workflow of your own.
2. Look at the trace of those runs with `honeyguide trace show`: which model answered,
   how many tokens, what it cost.
3. Set budgets for agents and for tenants before the first real traffic.
4. Put the model you use into an [eval suite](evals.md), and record the results as
   quality scores, so that routing decides on measurements.

## More

- [Model routing](routing.md#providers): every option of the two adapters, the
  scripted provider, and an adapter of your own.
- [Model routing](routing.md#configuration-files): a gateway built from a TOML, JSON or
  YAML file.
