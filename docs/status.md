# Status

Honeyguide is being built in the open, and its first release, 0.1.0, is not out yet. This
page says what is in the repository today. The rest of the documentation describes only
what is listed here as available.

## The five areas

| Area | Package | Status |
|---|---|---|
| Orchestration and durable execution | `honeyguide-core`, `honeyguide-runtime` | Available on `main` |
| Governed write-back | `honeyguide-actions` | Being built |
| Evaluation and trace debugging | `honeyguide-evals` | Planned for 0.1.0 |
| Memory and retrieval | `honeyguide-context` | Planned for 0.1.0 |
| Model routing | `honeyguide-routing` | Planned for 0.1.0 |

## Available today

Everything in this list has tests that run on SQLite and on Postgres in CI.

**Workflows.** Typed state with reducers, function nodes, agents and subgraphs as nodes,
edges, joins, conditional routing, routing from inside a node, fan-out over a list,
typed handoffs, and ready-made sequential, parallel and supervisor shapes.

**Durable execution.** A journal in Postgres or SQLite, a checkpoint after every step,
and resume after a worker dies. Completed calls are not repeated. Workers with leases
and heartbeats. A worker that lost its lease cannot write. Retries with backoff for
transient failures.

**Waiting.** Timers and signals that park a run without holding a worker, with deadlines
that survive restarts. Signals can be de-duplicated.

**Operating runs.** Idempotent start, cancel, retry, priorities, delayed start, fair
claiming across tenants with per-tenant concurrency limits, tenant isolation on every
read.

**Bounds.** Budgets for iterations, time, tokens, cost and tool calls on agents, graphs
and runs, and a step limit on every graph.

**Triggers.** Application events with de-duplication, and schedules by interval or cron.

**Versions.** Runs pinned to the workflow version they started with, several versions
registered side by side, explicit migration of a parked run, and detection of code that
changed without a new version number.

**Agents.** A bounded model loop with validated tool calls, typed answers, typed
handoffs between agents, versioned prompts, and trust labels on every piece of data that
enters a model's context.

**Traces and replay.** The journal as a trace with calls, visits, usage and
OpenTelemetry spans. Recorded replay, partial replay, forking a run at one call, and
comparing two traces.

**Testing.** A scripted model, a fake clock, crash points that can kill a real process,
and pytest fixtures for all of them.

## Not available yet

**Model providers.** Adapters for model providers are part of model routing. Until it
lands you pass your own model gateway to the runtime. The
[agents guide](guides/agents.md#the-model-gateway) shows how.

**Writes to external systems.** Governed write-back is being built: typed actions,
policy, approval of the exact change, a ledger with idempotency keys, conditional writes,
verification and reconciliation. Until it lands, keep writes to systems of record out
of workflows, because a step can run twice. See
[what happens after a crash](guides/workflows.md#what-happens-after-a-crash).

**Memory and retrieval, evaluation, model routing.** Planned for the first release and
not started on `main`.

**The command line tool.** The `honeyguide` command exists only as a placeholder.
Workers are started from Python for now, as shown in
[Workers](guides/workflows.md#workers).

**The reference application.** Lead assignment against a simulated CRM follows the
packages above.

**Packages on PyPI.** Until 0.1.0 is released, install from the repository as described
in [Getting started](getting-started.md#install).

## Compatibility

Honeyguide needs Python 3.11 or newer. It is tested on Python 3.11 and 3.13, on SQLite
and on Postgres 16.

Before 0.1.0, anything may change without notice, including the database schema.
