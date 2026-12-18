# Getting started

This page takes you from an empty directory to a workflow that survives the death of
the process that runs it. It takes about ten minutes and needs no database server and no
API key.

!!! note "What works today"
    Honeyguide is being built in the open and its first release is not out yet. This page
    covers what is finished: durable workflows, agents, governed write-back, memory and
    model routing. The [status page](status.md) lists every area and where it stands.

## Install

You need Python 3.11 or newer, [uv](https://docs.astral.sh/uv/) and git.

The packages are not on PyPI yet. Until the first release, install Honeyguide from the
repository:

```bash
git clone https://github.com/agncrow/honeyguide.git
cd honeyguide
uv sync
```

`uv sync` creates a virtual environment in `.venv` and installs every Honeyguide package
into it in editable mode. Run the commands on this page from the repository root.

## A first workflow

A workflow is a graph of nodes that read and update one typed state. This first one is
in the repository as `examples/quickstart/first_workflow.py`.

```python title="examples/quickstart/first_workflow.py"
--8<-- "examples/quickstart/first_workflow.py"
```

Run it:

```bash
uv run python examples/quickstart/first_workflow.py
```

```text
--8<-- "examples/quickstart/expected/first_workflow.txt"
```

Five things appear in that script, and they are most of what you need to know:

State
:   `OrderState` is a pydantic model. A node returns only the fields it wants to change.
    `log` is declared with the `append` reducer, so each node adds to the list instead of
    replacing it.

Steps
:   `price_order` is a step: a unit of work whose result is written to the journal before
    the workflow moves on. A step is where you call an API, read a file or run a query.

Nodes
:   `price` and `confirm` are plain async functions that take the context and the state.
    Everything a node does through the context (`ctx`) is recorded.

The graph
:   `Graph` wires the nodes together. `START` and `END` mark where a run begins and ends.

The runtime
:   `Runtime` executes graphs on a database. Here the database is a SQLite file,
    `quickstart.db`, which now holds the run and its journal. `Scope.system("acme")` says
    which tenant the run belongs to.

The numbered lines in the output are the run's journal. That one record is what makes a
run durable, and it is also its audit trail and its trace.

## Kill the worker

The journal is what lets a run outlive the process that executes it. The next example
proves it by killing a worker for real: it starts a child process that executes a
workflow, kills that process part of the way through, and lets a second worker finish
the run.

```bash
uv run python examples/quickstart/crash_and_resume.py
```

```text
--8<-- "examples/quickstart/expected/crash_and_resume.txt"
```

The workflow has two steps, `reserve_stock` and `email_customer`. The script runs it twice
and kills the first worker at a different moment each time.

In the first scenario the worker dies *after* the result of `reserve_stock` reached the
journal. The second worker reads the journal, sees that the step is done, and continues
with `email_customer`. Stock is reserved once.

In the second scenario the worker dies after `reserve_stock` did its work but *before*
the result reached the journal. Nobody can know whether the work was done, so the second
worker runs the step again. Stock is reserved twice.

That second scenario is the honest limit of a durable step: it runs *at least* once. Two
rules follow from it.

1. Make steps idempotent, so that running one twice is harmless.
2. Do not write to a system of record from a step. That is the job of governed
   write-back, which gives a write an idempotency key and reconciles an unknown outcome
   before it tries again. [Change a record in another system](#change-a-record-in-another-system)
   below shows it.

The full script is `examples/quickstart/crash_and_resume.py`. The part that matters is
that neither worker contains recovery code:

```python
--8<-- "examples/quickstart/crash_and_resume.py:workers"
```

## Wait for a person

A run can wait for hours or days. While it waits it is a row in the database: no worker
and no process is held, and the wait survives restarts and deployments.

```python title="examples/quickstart/wait_for_a_person.py"
--8<-- "examples/quickstart/wait_for_a_person.py"
```

```bash
uv run python examples/quickstart/wait_for_a_person.py
```

```text
--8<-- "examples/quickstart/expected/wait_for_a_person.txt"
```

`ctx.wait_signal` parks the run. `runtime.signal` delivers the answer from anywhere that
can reach the database, for example a web handler. If nobody answers in three days, the
node returns `Escalate` and the run ends in the `escalated` state instead of waiting
forever.

## Add an agent

An agent is a node that runs a model in a loop: the model may call tools, and the loop
ends when the model gives an answer or the agent's budget runs out.

```python title="examples/quickstart/agent_with_tools.py"
--8<-- "examples/quickstart/agent_with_tools.py:agent"
```

```bash
uv run python examples/quickstart/agent_with_tools.py
```

```text
--8<-- "examples/quickstart/expected/agent_with_tools.txt"
```

The model in this example is scripted, so it runs without an API key and prints the same
thing every time. Model calls and tool calls are journaled like steps, which means a run
that resumes after a crash does not pay for the same model call twice.

!!! note "Connecting a real model"
    Honeyguide reaches models through one small interface, the model gateway. For real
    models the gateway is the router, described [further down](#choose-a-model-for-each-call):
    `Runtime(db, model=router)`.

## Change a record in another system

An agent that only reads is easy to run. One that changes a CRM or a billing system must
not write twice after a crash, and must not write what nobody would have approved. In
Honeyguide a node or an agent *proposes* a typed action, and the action plane checks it,
asks policy, and writes.

An action is declared once, with the fields it may touch and the rules it has to keep:

```python title="examples/write-back/first_action.py"
--8<-- "examples/write-back/first_action.py:actions"
```

A node proposes it and gets a result back:

```python
--8<-- "examples/write-back/first_action.py:node"
```

```bash
uv run python examples/write-back/first_action.py
```

```text
--8<-- "examples/write-back/expected/first_action.txt"
```

The script writes to the simulated CRM that ships with Honeyguide. The first run changes
the record and leaves nine stages in the ledger. The same proposal again changes nothing,
and an owner who has left the company is refused by the action's own rule.

The [write-back guide](guides/write-back.md) continues from here: policy, approval by a
person, what happens when the target fails or the worker dies in the middle of a write,
and how to connect a system of your own.

## Give it something to read

An agent decides on what it is shown. Memory lives in the same database as the journal.
Application code stores documents and says how far their author can be trusted:

```python title="examples/memory/first_retrieval.py"
--8<-- "examples/memory/first_retrieval.py:ingest"
```

A node asks a question and gets the passages that answer it:

```python
--8<-- "examples/memory/first_retrieval.py:node"
```

```bash
uv run python examples/memory/first_retrieval.py
```

```text
--8<-- "examples/memory/expected/first_retrieval.txt"
```

Every passage comes back with its source and its trust label, found by keyword search,
by vector search or by both. The retrieval is one call in the journal, so the replay at
the end returns the recorded passage even though memory has changed since.

The [memory guide](guides/memory.md) continues from here: who can read what, live facts
from a system of record, playbooks, writes to memory that are reviewed before they are
used, and what outside text in memory does to the next write.

## Choose a model for each call

The examples so far used a scripted model. For real models, the runtime's gateway is a
router. It chooses a model for every call from a catalog that you own:

```python title="examples/routing/first_route.py"
--8<-- "examples/routing/first_route.py:catalog"
```

A call says what kind of work it is, and the response says how it was routed:

```python
--8<-- "examples/routing/first_route.py:call"
```

```bash
uv run python examples/routing/first_route.py
```

```text
--8<-- "examples/routing/expected/first_route.txt"
```

The providers in this example are scripted too, so it still needs no key. The small model
wins because it is much cheaper and faster, and the scores show by how much. A batch
call, where speed does not count, would go to the medium model first.

The [routing guide](guides/routing.md) continues from here: what the router does when a
provider fails, rules per tenant such as data residency, budgets, answers that must fit a
schema, measured quality, and the adapters for the Claude API and for servers that speak
the OpenAI chat format.

## Next steps

- [Durable workflows](guides/workflows.md) covers the whole workflow API: parallel
  branches, routing, retries, timers, signals, workers, schedules, versions and replay.
- [Agents and tools](guides/agents.md) covers agents, tools, typed handoffs and budgets.
- [Governed write-back](guides/write-back.md) covers actions, policy, approval, the
  ledger, crashes during a write, and connectors.
- [Memory and retrieval](guides/memory.md) covers storing and retrieving, access,
  governed memory writes, untrusted text, precomputed summaries and forgetting.
- [Model routing](guides/routing.md) covers the catalog, policies, fallbacks, budgets,
  cascades, caches, measured quality and the provider adapters.
- [Testing](guides/testing.md) shows how to test a workflow, including its behaviour
  when a worker dies.
- [Examples](examples.md) lists every runnable example in the repository.
