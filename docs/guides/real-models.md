# Model providers

The examples in this documentation use scripted models, so they run without a key and
print the same every time. This page connects agents and workflows to real models,
provider by provider: Claude, on the Claude API or on Amazon Bedrock and Vertex AI;
OpenAI; Gemini; other servers that speak the OpenAI chat format; a model on your own
machine; and an adapter of your own.

!!! warning "How the adapters are tested"
    The adapters for Claude and for OpenAI-compatible servers are tested against recorded
    HTTP exchanges, through the real client libraries, on every commit. A separate set of
    live tests in `tests/live` calls the Claude API, OpenAI, Gemini and Claude in Amazon
    Bedrock with a few short requests. It runs every night in the repository's Live APIs
    workflow, for each provider whose key is set as a secret there, and is skipped
    anywhere else. So far that is the Claude API only. Claude on Vertex AI has no live
    test. The scripts here and on
    [First agent](../getting-started/first-agent.md) run in CI without a key:
    `real_model.py` builds its router and sends nothing, and the first-agent scripts run
    with a scripted model in place of the provider. Try your set-up with a few calls
    before you rely on it.

## At a glance

<div class="hg-compare" markdown>

| | Claude | OpenAI | Another OpenAI-compatible server | A model on your machine |
|---|---|---|---|---|
| Adapter | `AnthropicProvider` | `OpenAICompatibleProvider` | The same | The same |
| Install | The [`anthropic` extra](../getting-started/installation.md#extras) | Nothing more | Nothing more | Nothing more |
| Credentials | Found by the Claude SDK: `ANTHROPIC_API_KEY`, or a profile from `ant auth login` | `OPENAI_API_KEY` | `api_key` or `api_key_env` | Usually none |
| By name | `anthropic:<model>` | `openai:<model>` | No: build a router | No: build a router |
| Tool calls | Yes | Yes | If the server supports them | If the server and the model support them |
| Structured answers | A JSON schema as the output format | A JSON schema in `response_format` | `json_schema`, `json_object` or the prompt | The same |
| Streaming | Yes. Every call streams underneath. | Yes, with token counts at the end | Yes, if the server streams | The same |
| Embeddings | No: the API has none | Yes | If the server has `/embeddings` | The same |
| Prices | From your catalog | From your catalog | From your catalog | From your catalog |
| Tested against | Recorded exchanges through the official SDK, and the live API every night | Recorded exchanges | Recorded exchanges and a stand-in server | Not tried against Ollama or vLLM |

</div>

Prices are never read from a provider. A model without a price in your catalog costs
nothing as far as a budget in money can tell; [Costs](#costs) has the details.

## Claude

**Install and sign in.** The adapter needs the `anthropic` extra, which `uv sync` in the
repository installs. The Claude SDK finds the credentials itself: sign in with
`ant auth login`, or set `ANTHROPIC_API_KEY`.

**By name.** `model="anthropic:claude-opus-5-5"`, on an agent, on `run_sync` or on
`Runtime.open`, builds a router with that one model.
[First agent](../getting-started/first-agent.md#the-whole-script) has a complete script.

**With prices and settings.** Build the catalog entry yourself. This is the router of
the script below, when it finds `ANTHROPIC_API_KEY`:

```python title="examples/routing/real_model.py"
--8<-- "examples/routing/real_model.py:router"
```

`forced_tool_choice=False` tells the router that the model rejects a request that forces
a tool call. The adapter's settings, such as effort, thinking, prompt caching and
fallbacks when the model declines a request, are in
[Model routing](routing.md#claude).

## Claude on Amazon Bedrock and Vertex AI { #claude-on-a-cloud-platform }

The same adapter reaches Claude through a cloud platform, with the platform's own
credentials and bill. Name the platform:

```python
from honeyguide.routing import AnthropicProvider

bedrock = AnthropicProvider("bedrock", platform="bedrock", region="us-east-1")
vertex = AnthropicProvider("vertex", platform="vertex", region="global", project_id="my-project")
```

| `platform` | What it reaches | Credentials | Model names | Extra |
|---|---|---|---|---|
| `"bedrock"` | Claude in Amazon Bedrock, through the Messages API | AWS credentials from the usual chain (environment, profile, role), or an Amazon Bedrock API key in `api_key` or `AWS_BEARER_TOKEN_BEDROCK` | With an `anthropic.` prefix | `bedrock` |
| `"bedrock-runtime"` | Amazon Bedrock's InvokeModel endpoint, for models Bedrock serves only there | The same | Inference profile IDs, such as `global.anthropic.` and the model's name, or their ARNs | `bedrock` |
| `"vertex"` | Claude on Vertex AI | Google's Application Default Credentials; `project_id` names the project | As Vertex AI lists them | `vertex` |

`region` falls back to `AWS_REGION` on Bedrock and to `CLOUD_ML_REGION` on Vertex AI.
`pip install "honeyguide[bedrock]"` or `"honeyguide[vertex]"` installs the `anthropic`
client library with what the platform's client needs. A client you built yourself from
the `anthropic` package can still be passed as `client=`; the adapter recognises its
platform by its class.

Some things the Claude API has are missing on these platforms, and the adapter says so
rather than sending a request that cannot work:

- **No server-side fallbacks.** `refusal_fallbacks` and `inference_geo` are refused. With
  `on_refusal="fallback"` in the routing policy, the router tries the next model in your
  catalog when one declines.
- **No Models API.** `health()` asks nothing and the catalog cannot be filled in from the
  platform, so write each entry in full, with its context window, its output limit and the
  platform's price.
- **Eager tool input streaming is off** unless a model's options turn it on, since not
  every platform accepts the field.
- **On InvokeModel**, prompt caching marks the end of the conversation, because that
  endpoint does not take automatic caching.

## Gemini

Gemini is reached through its OpenAI-compatible endpoint, which `GEMINI_BASE_URL` holds,
with a Gemini API key:

```python
from honeyguide.routing import GEMINI_BASE_URL, OpenAICompatibleProvider

gemini = OpenAICompatibleProvider("gemini", base_url=GEMINI_BASE_URL, api_key_env="GEMINI_API_KEY")
```

Give the model's catalog entry `options={"reasoning_effort": "low"}` to set how hard it
thinks; the values a model accepts are Google's. Gemini attaches a reasoning signature to
each tool call and refuses the next turn without it. The adapter keeps such fields with
the answer and sends them back when the conversation goes on with the same provider and
model, so an agent's tool loop works without anything from you. The endpoint is marked
beta by Google.

## OpenAI

**By name.** `model="openai:<model>"` calls OpenAI's Chat Completions API with the key in
`OPENAI_API_KEY`. No extra is needed.
[First agent](../getting-started/first-agent.md#the-whole-script) has a complete script.

**With prices and settings.** A name builds an `OpenAICompatibleProvider` named
`"openai"` with `base_url="https://api.openai.com/v1"`, `api_key_env="OPENAI_API_KEY"`
and `max_tokens_param="max_completion_tokens"`. Build the same provider yourself, and
give the model's catalog entry its `Pricing`, as the in-house server in
[Model routing](routing.md#claude) shows. Every option of the adapter is in
[OpenAI-compatible servers](routing.md#openai-compatible-servers).

## Another OpenAI-compatible server

Many hosted APIs speak the OpenAI chat format. Point `OpenAICompatibleProvider` at the
address, up to and including the version path, and name the key's environment variable
with `api_key_env`. Servers differ in small ways, and three options cover the common
ones: `max_tokens_param`, `structured_output` and `stream_usage`.

## A model on your machine

A local model server that speaks the OpenAI chat format, such as Ollama
(`http://localhost:11434/v1`) or vLLM (`http://localhost:8000/v1`), needs no key: without
`api_key` no `Authorization` header is sent. Agents need a model that can call tools.
[First agent](../getting-started/first-agent.md#the-whole-script) has a complete script
for Ollama. If the server rejects a JSON schema in `response_format`, pass
`structured_output="json_object"`: the schema then goes into the prompt, and the answer
is still checked against it.

## An adapter of your own

For any other API, subclass `BaseProvider` and implement one method that turns a request
into an answer. [Your own adapter](routing.md#your-own-adapter) shows one, and which
exceptions tell the router what to do after a failure.

## Try a provider with one script

`examples/routing/real_model.py` runs a small workflow on a real model. Without `--live`
it sends nothing: it builds the router and prints where the agent's call would go:

```bash
uv run python examples/routing/real_model.py
```

```text
--8<-- "examples/routing/expected/real_model.txt"
```

The workflow does not change. The router is passed to the runtime:

```python
--8<-- "examples/routing/real_model.py:run"
```

With `--live` it calls the model, and a run costs what your provider charges for one short
question.

=== "Claude"

    ```bash
    export ANTHROPIC_API_KEY=...
    uv run python examples/routing/real_model.py --live
    ```

=== "An OpenAI-compatible server"

    ```bash
    export MODEL_BASE_URL=https://api.example.com/v1
    export MODEL_NAME=the-name-the-server-uses
    export MODEL_API_KEY=...
    uv run python examples/routing/real_model.py --live
    ```

=== "A model on your machine"

    ```bash
    export MODEL_BASE_URL=http://localhost:11434/v1
    export MODEL_NAME=the-name-the-server-uses
    uv run python examples/routing/real_model.py --live
    ```

## Keys

- **`AnthropicProvider()`** without `api_key` lets the SDK find the credentials itself,
  for example in the `ANTHROPIC_API_KEY` environment variable. On a cloud platform the
  platform's own credentials are used, as [above](#claude-on-a-cloud-platform).
- **`OpenAICompatibleProvider(api_key_env="NAME")`** reads the key from that variable at
  each call. When the variable is not set, the adapter raises `ProviderAccessError`,
  which names the variable, and the router treats it like a wrong key.
- **In a configuration file**, a key is named by its environment variable, in
  `api_key_env`. A key that is written into the file is refused. The
  [routing guide](routing.md#configuration-files) shows a whole file.
- **With the gateway service**, the provider keys live in the service only, and the
  workers hold a key for the service. See [the gateway service](routing.md#the-gateway-service).

## When a call fails: troubleshooting { #when-a-call-fails }

What a run does depends on the kind of failure. These are the outcomes for one model,
tried while this page was written: against a stand-in OpenAI-compatible server, and
against the Claude API without a key and with a wrong one:

| Failure | What the router reports | What the run does |
|---|---|---|
| The server cannot be reached | `ModelsUnavailableError`: "provider 'server' is unreachable: ConnectError" | The runtime tries the call three times with a growing pause. A pause of more than two seconds pauses the run in between. After the third failure the run fails. |
| The key is wrong (HTTP 401) | `AllModelsFailedError`: "provider 'server' answered 401: ..." with the provider's message | Fails at once. A wrong key does not get better by trying again. |
| The model or the path does not exist (HTTP 404) | `AllModelsFailedError` with the provider's answer | Fails at once. |
| Every model is rate limited | `ModelsRateLimitedError`, with the shortest wait | Waits for that time and tries again. A wait of more than two seconds pauses the run. |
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

A model named by a string, such as `"anthropic:claude-opus-5-5"`, has no price, so its
calls cost nothing as far as a limit in money can tell: `max_cost_usd` of an agent's
budget and a tenant's spending limit never stop it, while limits in tokens and turns
still do. For limits in money, build the catalog with prices, as
[Claude](#claude) shows: `Pricing(input=..., output=..., cache_read=..., cache_write=...)`,
in dollars per million tokens.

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
- [Help and contributing](../project/help.md#live-tests): running the live tests with
  your own keys.
- [Model routing](routing.md#configuration-files): a gateway built from a TOML, JSON or
  YAML file.
