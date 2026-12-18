# Honeyguide

Honeyguide is an open-source framework for building AI agents that can be trusted with
live systems. It provides durable orchestration, governed write-back, evaluation, memory
and model routing, all on one journal.

[Get started](getting-started.md){ .md-button .md-button--primary }
[Examples](examples.md){ .md-button }

!!! note "The first release is 0.1.0"
    All five areas work and are documented here: durable workflows and agents, governed
    write-back, memory, model routing and evaluation. The [status page](status.md) says
    exactly what is available, what is not, and what the known limits are.

## What it looks like

A workflow is a graph of nodes over a typed state. The runtime journals everything a run
does, so a run survives the death of its worker and can wait for days without holding a
process.

```python
--8<-- "examples/quickstart/wait_for_a_person.py:workflow"
```

This workflow parks until a person answers, for up to three days, and holds no worker
while it waits. [Getting started](getting-started.md) runs it, and then kills a worker in
the middle of a run to show what the journal is for.

## Documentation

- [Getting started](getting-started.md): install, a first workflow, a crash, a wait, an
  agent, a governed write, a retrieval from memory and a routed model call, in about ten
  minutes.
- [Durable workflows](guides/workflows.md): state, routing, steps, retries, timers,
  signals, workers, schedules, versions, traces and replay.
- [Agents and tools](guides/agents.md): agents, tools, typed answers, handoffs between
  agents and budgets.
- [Governed write-back](guides/write-back.md): typed actions, policy, approval of the
  exact change, the ledger, crashes during a write, and connectors.
- [Memory and retrieval](guides/memory.md): storing and retrieving, who can read what,
  live facts, playbooks, governed memory writes, untrusted text, and forgetting.
- [Model routing](guides/routing.md): a catalog of models, rules per tenant and task,
  fallbacks, budgets, structured output, cascades, caches, measured quality, and the
  provider adapters.
- [Evaluation](guides/evals.md): suites of cases, checks, pass rates with intervals, a
  baseline and a gate for CI, recorded runs as cases, judges, reviews by people, and
  suites under attack.
- [Testing](guides/testing.md): testing a workflow, including what it does when a
  worker dies.
- [The command line](guides/commands.md): starting runs and workers, approvals, kill
  switches, traces, replay and eval suites from a terminal.
- [Examples](examples.md): every runnable example, with its output.
- Reference: [`honeyguide.core`](reference/core.md),
  [`honeyguide.runtime`](reference/runtime.md),
  [`honeyguide.actions`](reference/actions.md),
  [`honeyguide.context`](reference/context.md),
  [`honeyguide.routing`](reference/routing.md) and
  [`honeyguide.evals`](reference/evals.md).
- [RFCs](rfcs/index.md): the contracts that other code may rely on: actions, handoffs,
  workflow state and the trace record.
- [Status](status.md): what is available today.

## Where Honeyguide fits

Honeyguide is a complete agent framework for Python. You write your agents directly
against it, and you do not need LangChain or LangGraph underneath. It sits at the same
layer as LangGraph, Pydantic AI and the OpenAI Agents SDK.

What is different is how much of the stack it covers. An agent that runs in production
needs more than an orchestration library, and teams usually assemble the rest from
separate tools. Honeyguide provides those parts as one runtime:

| What a production agent needs | A typical stack today | In Honeyguide |
|---|---|---|
| Multi-agent orchestration that survives crashes and restarts | An agent framework such as LangGraph, plus a durable execution engine such as Temporal | `honeyguide-core` and `honeyguide-runtime` |
| Safe writes to live systems | Custom code, written again by each team | `honeyguide-actions` |
| Evaluation, regression tests and trace debugging | A separate service such as LangSmith | `honeyguide-evals` |
| Memory and retrieval | A vector database and glue code | `honeyguide-context` |
| Model routing across providers | A gateway such as LiteLLM | `honeyguide-routing` |

Every part records into the same journal in Postgres, so one record of a run serves as
its durability log, its audit trail, its trace and its evaluation case. Postgres is the
only service Honeyguide requires.

Honeyguide is aimed at agents that change real business systems, such as a CRM, a billing
system or a ticketing system, where a duplicated or wrong write has a cost. For an
assistant that only reads and answers, a lighter framework is enough.

If you already use another framework, you do not have to migrate to benefit. The
write-back and evaluation packages are designed to run on their own next to it. Adapters
for LangGraph, Pydantic AI and the OpenAI Agents SDK are planned and are not part of the
first release.
