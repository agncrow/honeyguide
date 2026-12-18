# Multi-agent workflow

**Goal:** one agent qualifies a lead and hands it to another, which picks an owner.
**Target time:** 10 minutes.
**You need:** [First agent](../getting-started/first-agent.md). The model is scripted.

## Two agents and a handoff

```python title="examples/quickstart/two_agents.py"
--8<-- "examples/quickstart/two_agents.py:agents"
```

`QualifiedLead` is the handoff: a typed message from the qualifier to the assigner. The
qualifier's model sees it as a tool, `handoff_to_assigner`, whose arguments are the
fields of the message. The assigner declares with `accepts=QualifiedLead` what it takes.

There is no edge from the qualifier to the assigner. The qualifier reaches the assigner
through its handoff, and the graph knows that it may, because the handoff names it.

## Run it

```bash
uv run python examples/quickstart/two_agents.py
```

```text
--8<-- "examples/quickstart/expected/two_agents.txt"
```

## What happened

The qualifier called its tool, then handed the lead over. The runtime validated the
handoff against `QualifiedLead` before the assigner ran. A handoff that does not fit is
sent back to the model with the error, and the work does not move.

A handoff cannot carry the tenant or the user the run acts for. The runtime attaches both
itself, so a model cannot hand work to another agent under another tenant's name.

The trace records the handoff with its payload, so a test or an eval case can check what
one agent told the other.

## Next

- [Agents and tools](../guides/agents.md#handoffs-between-agents) covers handoffs, versions of a handoff
  schema, and handoffs whose fields are limited to known values.
- [Evaluate an agent](evaluation.md): measure how often an agent gets a case right.
