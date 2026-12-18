# Five-minute quickstart

**Goal:** run a first workflow and read the journal of what it did.
**Target time:** 5 minutes.
**You need:** Honeyguide [installed from the repository](installation.md). No database
server and no API key.

## The workflow

A workflow is a graph of nodes that read and update one typed state. This one prices an
order and confirms it. It is in the repository as `examples/quickstart/first_workflow.py`.

```python title="examples/quickstart/first_workflow.py"
--8<-- "examples/quickstart/first_workflow.py"
```

## Run it

```bash
uv run python examples/quickstart/first_workflow.py
```

```text
--8<-- "examples/quickstart/expected/first_workflow.txt"
```

## What happened

Five things appear in that script, and they are most of what you need to know.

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

## Look at the run again

The run is in `quickstart.db`, so the command line can show it after the script has
ended. Name the database once, list the runs of the tenant, and write the trace of the
run to a file:

```bash
export HONEYGUIDE_DATABASE_URL=sqlite:///quickstart.db
uv run honeyguide runs list --tenant acme
uv run honeyguide trace export <run id> --tenant acme -o order.json
uv run honeyguide trace show order.json
```

```text
run run_01a28a9978fd76a48cc7cff9b8b2ad8c: order 1, completed
1 call, 0 model calls, 0 tool calls, 0 tokens, $0, 4 ms

#  node   call              status     time
1  price  step price_order  completed  0 ms
```

The step is the one call the run made. `honeyguide trace view order.json -o order.html`
writes the same run as a page to open in a browser. [Debugging](../guides/debugging.md)
shows what such pages look like for a run with an agent and a governed write.

## Next

- [First agent](first-agent.md) puts a model into a node.
- [Crash recovery](../tutorials/crash-recovery.md) shows what the journal is for: it
  kills a worker in the middle of a run.
- [Core concepts](concepts.md) defines the words used on this page.
