---
title: Honeyguide
description: An open-source Python framework for reliable AI agents that work with real-world systems.
hide:
  - navigation
  - toc
---

<div class="hg-hero" markdown>

# Build reliable AI agents for real-world systems

An open-source Python framework for durable agent workflows, safe actions, memory,
evaluation and model routing.
{ .hg-lead }

**One runtime. One execution journal.**
{ .hg-tagline }

Build agents that recover from failures, act within the permissions you define, and
leave an auditable record of their decisions.
{ .hg-lead }

[Get started](getting-started/index.md){ .md-button .md-button--primary }
[View on GitHub](https://github.com/agncrow/honeyguide){ .md-button }

`pip install honeyguide` · [PyPI](https://pypi.org/project/honeyguide/) · Python 3.11 or newer · MIT or Apache-2.0 · Version 0.3.0, an early release ([status](status.md))
{ .hg-facts }

</div>

Honeyguide is an open-source Python framework for agents that change real business
systems, such as a CRM, a billing system or a ticketing system. You write your workflows
and agents against it directly. Everything a run does is written to one journal in your
own database, and that one record is what lets a run survive a crash, what an auditor
reads, what you debug with and what you evaluate.

<div class="grid cards" markdown>

-   :material-backup-restore:{ .lg .middle } **Durable workflows**

    ---

    A run survives the death of its worker and can wait for days without holding a
    process. Another worker continues from the journal.

    [:octicons-arrow-right-24: Durable workflows](guides/workflows.md)

-   :material-shield-check-outline:{ .lg .middle } **Safe actions**

    ---

    An agent proposes a typed change. Policy decides, a person approves the exact change
    where you require it, and after a crash the plane checks whether the write landed
    before it sends anything again.

    [:octicons-arrow-right-24: Safe actions](guides/write-back.md)

-   :material-database-search-outline:{ .lg .middle } **Context and memory**

    ---

    Retrieval returns every passage with its source and its trust label. Access is
    decided per tenant and user, and writes to memory are reviewed before they are used.

    [:octicons-arrow-right-24: Memory and retrieval](guides/memory.md)

-   :material-clipboard-check-outline:{ .lg .middle } **Evaluation**

    ---

    Suites of cases with pass rates and confidence intervals, a baseline and a gate for
    CI, and recorded runs that become cases.

    [:octicons-arrow-right-24: Evaluation](guides/evals.md)

-   :material-call-split:{ .lg .middle } **Model routing**

    ---

    A catalog of models that you own. The router picks one for each call, falls back
    when a provider fails, and checks each call against the tenant's budget.

    [:octicons-arrow-right-24: Model routing](guides/routing.md)

-   :material-timeline-text-outline:{ .lg .middle } **Execution journal**

    ---

    One ordered record of every call a run makes. It is the durability log, the audit
    trail, the trace and the evaluation case at the same time.

    [:octicons-arrow-right-24: Execution journal](architecture/journal.md)

</div>

## Start here

<div class="grid cards" markdown>

-   :material-timer-outline:{ .lg .middle } **Five-minute quickstart**

    ---

    Install Honeyguide and run a first workflow. No database server and no API key.

    [:octicons-arrow-right-24: Quickstart](getting-started/quickstart.md)

-   :material-robot-outline:{ .lg .middle } **First agent**

    ---

    The smallest agent, then one with a tool, a typed answer and a budget.

    [:octicons-arrow-right-24: First agent](getting-started/first-agent.md)

-   :material-sitemap-outline:{ .lg .middle } **Core concepts**

    ---

    Workflow, node, step, state, agent, action, journal: what each word means here.

    [:octicons-arrow-right-24: Core concepts](getting-started/concepts.md)

</div>

## Quick examples

=== "An agent"

    ```python
    --8<-- "examples/quickstart/first_agent.py:agent"
    ```

    An agent runs a bounded loop of model calls and tool calls and returns a validated,
    structured answer. A plain function is a tool. `triager.run_sync(text, model="anthropic:claude-opus-5-5")`
    runs it on its own, and a workflow runs it as one of its steps.
    [First agent](getting-started/first-agent.md) shows both.

=== "A durable workflow"

    ```python
    --8<-- "examples/quickstart/wait_for_a_person.py:workflow"
    ```

    This workflow pauses until a person answers, for up to three days, and holds no
    worker while it waits. [Human-in-the-loop](tutorials/human-in-the-loop.md) runs it.

=== "A safe write"

    ```python
    --8<-- "examples/write-back/first_action.py:actions"
    ```

    An action names the fields it may touch and the rules it has to keep. A node or an
    agent proposes it, and the action plane decides and writes.
    [Safe actions](tutorials/safe-actions.md) runs it.

## Why Honeyguide?

Honeyguide sits at the same layer as LangGraph, Pydantic AI and the OpenAI Agents SDK,
and you do not need any of them underneath. Other frameworks cover some of these
capabilities too. What Honeyguide adds is that all of them are built on one runtime and
write to one journal, so they work together without glue code, and a run's single
record is its recovery log, its audit trail, its trace and its evaluation case.

| Capability | Honeyguide's approach | Package |
|---|---|---|
| Durable execution | Every call a run makes is written to the journal in your database. If a worker dies, another one continues the run from there, and a run can wait days for a person or a timer without holding a process. | `honeyguide-core`, `honeyguide-runtime` |
| Safe actions | An agent proposes a typed change. Policy decides, a person approves the exact change where you require it, a ledger records it, and after a crash the plane checks the target before it sends anything again. | `honeyguide-actions` |
| Memory and retrieval | Every passage comes with its source and its trust label, access is decided per tenant and user, and writes to memory are reviewed before they are used. | `honeyguide-context` |
| Evaluation and tracing | Suites with pass rates and confidence intervals, a baseline and a gate for CI, recorded runs that become cases, replay, and a page for any run. | `honeyguide-evals` |
| Model routing | A catalog of models that you own. The router picks a model for each call from measured quality, price, speed and reliability, falls back when a provider fails, and checks each call against the tenant's budget. | `honeyguide-routing` |

Honeyguide needs no service to start: runs are kept in a SQLite file that it sets up
itself. In production, Postgres is the only service it requires. For an assistant that
only reads and answers, a lighter framework is enough. Safe actions and evaluation can also be called
from code outside a Honeyguide workflow, and any agent or app that calls tools over MCP
can put its writes behind policy and approval through the
[governed MCP proxy](guides/mcp.md). Other programs start runs and decide approvals over
the [HTTP API](guides/server.md).

!!! note "An early release"
    0.3.0 is an early release. All five areas work and are tested, and nothing has run
    in production yet. The [status page](status.md) says what is available, what is not,
    and what the known limits are.
