# First agent

**Goal:** an agent that answers a question, then one that uses a tool, gives an answer of
a fixed shape and stays inside a budget.
**Target time:** 10 minutes.
**You need:** Honeyguide [installed from the repository](installation.md). No API key:
the model is scripted until the last section.

## The smallest agent

An agent is a node that runs a model. This one has instructions, and it writes the
model's answer into a field of the state.

```python title="examples/quickstart/first_agent.py"
--8<-- "examples/quickstart/first_agent.py:agent"
```

It runs like any workflow. The runtime is given the model gateway, here a scripted model
that returns one answer:

```python
--8<-- "examples/quickstart/first_agent.py:run"
```

```bash
uv run python examples/quickstart/first_agent.py
```

```text
--8<-- "examples/quickstart/expected/first_agent.txt"
```

The model saw two messages: the agent's instructions as the system message, and the
state of the run as the user message. `output_key` names the state field that receives
the answer.

There is no separate API for a single agent. A graph with one node is the shortest way to
run one, and it gives the agent everything a workflow has: the journal, recovery after a
crash, traces and evaluation.

## Tools, a typed answer and a budget

```python title="examples/quickstart/agent_with_tools.py"
--8<-- "examples/quickstart/agent_with_tools.py:agent"
```

Tools
:   `@tool` turns an async function into a tool. Its name, its docstring and the types of
    its parameters become the description the model sees. The runtime checks the
    arguments of every call against them before the function runs.

A typed answer
:   `output_type=Triage` asks the model for an answer of that shape. The runtime
    validates the answer, and an answer that does not fit is sent back to the model with
    the error, inside the same budget.

A budget
:   `Budget(max_iterations=4, max_cost_usd=0.10)` bounds the loop. When a limit is
    reached the agent stops, and the run ends as `stopped`, or as `escalated` with
    `on_budget="escalate"`. It does not spin.

```bash
uv run python examples/quickstart/agent_with_tools.py
```

```text
--8<-- "examples/quickstart/expected/agent_with_tools.txt"
```

The trajectory is the path of the agent: a model call that asked for the tool, the tool
call, and a second model call that gave the answer.

## What the journal does for an agent

A model call and a tool call are journaled calls, like a step. Once the answer of a call
is in the journal, a run that resumes after a crash uses the recorded answer and does not
call the model again. A call that was still waiting for its answer when the worker died
is made again, so the provider may bill that one call twice.

The same record is the trace of the run, which is what the
[trace commands](../guides/debugging.md) show and what an
[eval suite](../tutorials/evaluation.md) checks.

## A real model

For a real model, the model gateway is the router. It chooses a model from a catalog that
you own, and it reaches the provider through an adapter. This router has one model, from
whatever the environment holds:

```python title="examples/routing/real_model.py"
--8<-- "examples/routing/real_model.py:router"
```

The agent and the runtime do not change: `Runtime.open(url, model=router)`.

```bash
ANTHROPIC_API_KEY=... uv run python examples/routing/real_model.py --live
```

Without `--live` the script sends nothing and prints where the agent's call would go:

```text
--8<-- "examples/routing/expected/real_model.txt"
```

[Real models](../guides/real-models.md) covers the providers, keys, local models, what
happens when a provider cannot be reached, and how the adapters are tested.

## Next

- [Multi-agent workflow](../tutorials/multi-agent.md) hands work from one agent to
  another with a typed handoff.
- [Evaluate an agent](../tutorials/evaluation.md) measures how often this kind of agent
  gets a case right.
- [Agents and tools](../guides/agents.md) is the whole agent API.
