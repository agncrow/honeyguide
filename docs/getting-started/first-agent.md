# First agent

**Goal:** an agent with a tool and an answer of a fixed shape, run with one call; then
the same kind of agent in a durable workflow.
**Target time:** 10 minutes.
**You need:** Honeyguide [installed from the repository](installation.md). No API key:
the model is scripted until [With a real model](#with-a-real-model).

## The smallest agent

An agent is a model in a bounded loop. It has instructions, the tools it may call, and
the shape its answer must have:

```python title="examples/quickstart/first_agent.py"
--8<-- "examples/quickstart/first_agent.py:agent"
```

Tools
:   A tool is a function. Its name, its docstring and the types of its parameters become
    the description the model sees, and the runtime checks the arguments of every call
    against them before the function runs. A plain function runs in a worker thread; an
    `async def` function runs on the event loop.

A typed answer
:   `output_type=Triage` asks the model for an answer of that shape. The runtime
    validates the answer, and an answer that does not fit is sent back to the model with
    the error.

`run_sync` runs the agent once on a text and returns its result. Here a scripted model
stands in for a real one, so the example needs no key:

```python
--8<-- "examples/quickstart/first_agent.py:run"
```

```bash
uv run python examples/quickstart/first_agent.py
```

```text
--8<-- "examples/quickstart/expected/first_agent.txt"
```

The result holds the `status`, the `output` as an instance of `Triage`, the `reason`
when the agent ended without an answer, and the `trace` of the run, which shows the path
the agent took:

```python
--8<-- "examples/quickstart/first_agent.py:trace"
```

A model call asked for the tool, the tool ran, and a second model call gave the answer.
In async code, `await triager.run(...)` does the same as `run_sync`.

## With a real model

Name the model instead of passing a scripted one, as `provider:model`:

```python
result = triager.run_sync("I was charged twice for order A-100.", model="anthropic:claude-opus-5-5")
```

Or give the agent its model, `Agent(..., model="anthropic:claude-opus-5-5")`, and call
`triager.run_sync(ticket)`.

| Name | Needs |
|---|---|
| `anthropic:<model>` | The `anthropic` extra, `pip install "honeyguide[anthropic]"`, and a key in `ANTHROPIC_API_KEY`. |
| `openai:<model>` | A key in `OPENAI_API_KEY`. |

Without a key the call is retried, and then `run_sync` raises `CallFailedError` with the
provider's message, `Could not resolve authentication method` for Claude. A wrong key
fails at once with the provider's `401`.

A name builds a router with that one model and no prices, so a budget in money cannot
see what the calls cost. For prices, several models with fallbacks, a local model server
or a gateway service, build the router yourself; [Real models](../guides/real-models.md)
shows how, and how the adapters are tested.

## A budget

`Budget(max_iterations=4, max_cost_usd=0.10)` on the agent bounds its loop. When a limit
is reached the agent stops, and the result's `status` is `stopped`, or `escalated` with
`on_budget="escalate"`. It does not spin. The `reason` names the limit:
`agent 'triage' exhausted its budget (max_iterations)`.
`run_sync(..., budget=...)` limits the whole run on top of that.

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
- [Agents and tools](../guides/agents.md) is the whole agent API.
