# honeyguide.core

Everything an application imports to define workflows and agents: the graph builder, the
state reducers, steps, agents, tools, handoffs, budgets and the trace format.

```python
from honeyguide.core import END, START, Agent, Budget, Context, Graph, Scope, step, tool
```

## Graphs

::: honeyguide.core.graph.Graph

::: honeyguide.core.graph.Command

::: honeyguide.core.graph.Send

::: honeyguide.core.graph.Stop

::: honeyguide.core.graph.Escalate

::: honeyguide.core.patterns.sequential

::: honeyguide.core.patterns.add_parallel

::: honeyguide.core.patterns.supervisor

## Steps

::: honeyguide.core.step.step

::: honeyguide.core.step.RetryPolicy

## The context

::: honeyguide.core.context.Context

## Agents and tools

::: honeyguide.core.agent.Agent

::: honeyguide.core.agent.Prompt

::: honeyguide.core.agent.HandoffTarget

::: honeyguide.core.tools.tool

::: honeyguide.core.handoff.Handoff

::: honeyguide.core.budget.Budget

## Tenants and principals

::: honeyguide.core.scope.Scope

::: honeyguide.core.scope.Principal

## Models

::: honeyguide.core.llm.ModelGateway

::: honeyguide.core.llm.ModelRequest

::: honeyguide.core.llm.ModelResponse

::: honeyguide.core.llm.Message

## Runs and traces

::: honeyguide.core.journal.RunRecord

::: honeyguide.core.journal.RunStatus

::: honeyguide.core.trace.Trace

## Test helpers

::: honeyguide.core.testing.ScriptedModel

::: honeyguide.core.testing.LocalContext

::: honeyguide.core.testing.crash_at

::: honeyguide.core.testing.SimulatedCrash
