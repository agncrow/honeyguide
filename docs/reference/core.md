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

## Actions

The contracts between an agent and the [action plane](actions.md).

::: honeyguide.core.actions.ActionResult

::: honeyguide.core.actions.ActionStatus

::: honeyguide.core.actions.ActionDiff

::: honeyguide.core.actions.FieldChange

::: honeyguide.core.actions.ActionProposal

::: honeyguide.core.actions.ActionOrigin

::: honeyguide.core.actions.RiskClass

::: honeyguide.core.actions.PolicyDecision

::: honeyguide.core.actions.PolicyEffect

## Connectors

::: honeyguide.core.connectors.Connector

::: honeyguide.core.connectors.ConnectorCapabilities

::: honeyguide.core.connectors.ObjectSpec

::: honeyguide.core.connectors.FieldSpec

::: honeyguide.core.connectors.Record

::: honeyguide.core.connectors.WriteReceipt

## Memory

The contracts between a node and [memory](context.md).

::: honeyguide.core.memory.ContextQuery

::: honeyguide.core.memory.LookupSpec

::: honeyguide.core.memory.ContextBundle

::: honeyguide.core.memory.ContextItem

::: honeyguide.core.memory.MemoryLayer

::: honeyguide.core.memory.MemoryWrite

::: honeyguide.core.memory.MemoryWriteResult

::: honeyguide.core.memory.ContextProvider

## Provenance

::: honeyguide.core.provenance.Provenance

::: honeyguide.core.provenance.Label

::: honeyguide.core.provenance.TrustLevel

## Kill switches

::: honeyguide.core.controls.ControlStore

::: honeyguide.core.controls.control_keys

## Errors

::: honeyguide.core.errors.HoneyguideError

::: honeyguide.core.errors.TransientError

::: honeyguide.core.errors.RateLimitedError

::: honeyguide.core.errors.PermanentError

::: honeyguide.core.errors.NotFoundError

::: honeyguide.core.errors.VersionConflictError

::: honeyguide.core.errors.UncertainOutcomeError

::: honeyguide.core.errors.ValidationFailedError

::: honeyguide.core.errors.TenantIsolationError

::: honeyguide.core.errors.ConfigurationError

## Test helpers

::: honeyguide.core.testing.ScriptedModel

::: honeyguide.core.testing.LocalContext

::: honeyguide.core.testing.crash_at

::: honeyguide.core.testing.SimulatedCrash
