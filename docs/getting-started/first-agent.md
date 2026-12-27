# First agent

**Goal:** an agent with a tool and a validated, structured answer, run with one call;
then the same kind of agent in a durable workflow.
**Target time:** 10 minutes.
**You need:** Honeyguide [installed](installation.md). The first script needs no API key.

## The whole script

Each tab is a complete script. Copy it into a file of your own, or run it from the
repository as shown.

=== "Scripted, no key"

    A scripted model gives the answers a real model would give, so this script needs no
    key and prints the same every time.

    ```python title="examples/quickstart/first_agent.py"
    --8<-- "examples/quickstart/first_agent.py"
    ```

    ```bash
    uv run python examples/quickstart/first_agent.py
    ```

    ```text
    --8<-- "examples/quickstart/expected/first_agent.txt"
    ```

=== "Claude"

    **Before you run it:** the `anthropic` extra, which `uv sync` in the repository
    installs ([in a project of your own](installation.md#extras)), and credentials the
    Claude SDK can find: sign in with `ant auth login`, or set `ANTHROPIC_API_KEY`.

    ```python title="examples/providers/first_agent_claude.py"
    --8<-- "examples/providers/first_agent_claude.py"
    ```

    ```bash
    export ANTHROPIC_API_KEY=...   # or sign in once with: ant auth login
    uv run python examples/providers/first_agent_claude.py
    ```

    It prints `completed`, then the answer, such as `category='billing' reply='...'`.
    The wording of the reply is the model's.

=== "OpenAI"

    **Before you run it:** a key in `OPENAI_API_KEY`. No extra is needed. The model is
    one from OpenAI's list of models on 18 December 2026; any model your account can
    call through Chat Completions works.

    ```python title="examples/providers/first_agent_openai.py"
    --8<-- "examples/providers/first_agent_openai.py"
    ```

    ```bash
    export OPENAI_API_KEY=...
    uv run python examples/providers/first_agent_openai.py
    ```

=== "A model on your machine"

    **Before you run it:** a model server that speaks the OpenAI chat format, with a
    model that can call tools. The script uses [Ollama](https://ollama.com) at its
    default address, after `ollama pull qwen3:8b`. For another server, such as vLLM at
    `http://localhost:8000/v1`, change the base URL and the model name.

    ```python title="examples/providers/first_agent_local.py"
    --8<-- "examples/providers/first_agent_local.py"
    ```

    ```bash
    uv run python examples/providers/first_agent_local.py
    ```

    If the server rejects a JSON schema in `response_format`, pass
    `structured_output="json_object"` to `OpenAICompatibleProvider`: the schema then goes
    into the prompt, and the answer is still checked against it.

!!! warning "What is tested here"
    CI runs every script on this page. The three that call a provider run with a
    scripted model in place of the line that names the model, so CI checks everything
    except the provider's answers. The provider adapters are tested against recorded
    HTTP exchanges, and the one for Claude also against the live service every night.
    [Model providers](../guides/real-models.md) has the details and what each failure looks
    like.

## The parts

An agent executes within a bounded loop of model calls and tool calls. It has
instructions, the tools it may call, and the type its answer must have:

```python title="examples/quickstart/first_agent.py"
--8<-- "examples/quickstart/first_agent.py:agent"
```

Tools
:   A tool is a function. Its name, its docstring and the types of its parameters become
    the description the model sees, and the runtime checks the arguments of every call
    against them before the function runs. A plain function runs in a worker thread; an
    `async def` function runs on the event loop.

A structured answer
:   `output_type=Triage` asks the model for an answer of that type. The runtime
    validates the answer, and an answer that does not fit is sent back to the model with
    the error.

The model
:   `model=` takes a name, `provider:model`, as in the Claude and OpenAI scripts, or a
    router you built, as in the local one. `Agent(..., model="anthropic:claude-opus-5-5")`
    gives the agent its model once, and `triager.run_sync(ticket)` then needs none.

`run_sync` runs the agent once on a text and returns its result:

```python
--8<-- "examples/quickstart/first_agent.py:run"
```

The result holds the `status`, the `output` as an instance of `Triage`, the `reason`
when the agent ended without an answer, and the `trace` of the run, which shows the path
the agent took:

```python
--8<-- "examples/quickstart/first_agent.py:trace"
```

A model call asked for the tool, the tool ran, and a second model call gave the answer.
In async code, `await triager.run(...)` does the same as `run_sync`.

**When the provider refuses.** Without credentials, the call is tried three times, and
then `run_sync` raises `CallFailedError` with the provider's message, for Claude
`Could not resolve authentication method`. A wrong key fails at once with the provider's
`401`.

## A budget

Every agent runs within a budget, so a loop cannot go on without end. Without a
`budget`, an agent gets the defaults: 12 turns, 600 seconds, 200,000 tokens, 40 tool
calls and $5. `Budget(max_iterations=4, max_cost_usd=0.10)` sets tighter limits. When a
limit is reached, execution ends: the result's `status` is `stopped`, or `escalated`
with `on_budget="escalate"`, and the `reason` names the limit:
`agent 'triage' exhausted its budget (max_iterations)`. `run_sync(..., budget=...)`
limits the whole run on top of that.

!!! warning "A limit in money needs prices"
    The cost of a call is computed from the prices in the model catalog. A model named by
    a string, such as `"anthropic:claude-opus-5-5"`, has no price, so its calls cost
    nothing as far as `max_cost_usd` can tell, and only the other limits end the loop.
    To enforce a limit in money, build a router whose catalog has the model's prices, as
    [Costs](../guides/real-models.md#costs) shows.

## In a workflow

`run_sync` journals the run in a database in memory, which is gone when the call
returns. That is enough for a script or a test. For a run that survives a crash, waits
for a person, hands work to another agent, proposes changes or reads memory, put the
agent in a graph on a runtime:

```python title="examples/quickstart/agent_with_tools.py"
--8<-- "examples/quickstart/agent_with_tools.py:agent"
```

In a graph the agent reads the state of the run, and `output_key` names the state field
that receives its answer. The graph and the runtime are what the
[quickstart](quickstart.md) showed:

```bash
uv run python examples/quickstart/agent_with_tools.py
```

```text
--8<-- "examples/quickstart/expected/agent_with_tools.txt"
```

The runtime gets the model, by name or as a router: `Runtime.open(url, model=...)`.
Every agent of every workflow on that runtime uses it.

## What the journal does for an agent

A model call and a tool call are journaled calls, like a step. Once the answer of a call
is in the journal, a run that resumes after a crash uses the recorded answer and does not
call the model again. A call that was still waiting for its answer when the worker died
is made again, so the provider may bill that one call twice.

The same record is the trace of the run, which is what the
[trace commands](../guides/debugging.md) show and what an
[eval suite](../tutorials/evaluation.md) checks.

## Next

- [Multi-agent workflow](../tutorials/multi-agent.md) hands work from one agent to
  another with a typed handoff.
- [Evaluate an agent](../tutorials/evaluation.md) measures how often this kind of agent
  gets a case right.
- [Agents and tools](../guides/agents.md) is the complete agent API reference.
