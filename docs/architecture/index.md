# System overview

Honeyguide is a library, not a server. Your application and your workers import the
packages, and they meet in one database. There is no Honeyguide service in between that
you have to run, and Postgres is the only service it requires.

What holds the parts together is the journal: one ordered record of everything a run
does. Each component writes its part of the story into it, and each use of a run reads it
back.

<figure class="hg-diagram">
--8<-- "docs/assets/diagrams/architecture.svg"
<figcaption>Five components around one journal. The same record of a run is what recovery, an audit, debugging and evaluation read.</figcaption>
</figure>

## The components

| Package | What it does | What it writes to the journal | Its own tables |
|---|---|---|---|
| `honeyguide-core` | Graphs, state, agents, tools, steps, handoffs, scopes and the records every other package shares. | Nothing itself. It defines the records. | `hg_controls` (kill switches), `hg_quality_observations`, `hg_migrations` |
| `honeyguide-runtime` | Executes runs: claims, leases, parallel execution cycles, timers, signals, schedules, versions, traces and replay. | Every call with its input and its result, every node visit, every checkpoint. | `hg_runs`, `hg_journal`, `hg_signals`, `hg_schedules`, `hg_graph_versions`, `hg_tenant_limits` |
| `honeyguide-actions` | Governed writes to systems of record: validation, preview, policy, approval, guards, the write, verification and reconciliation. | Each stage of an action that a run proposed. | `hg_actions`, `hg_action_events`, `hg_approvals`, `hg_approval_delegations`, `hg_action_throttles` |
| `honeyguide-context` | Memory: storing, retrieving, access per tenant and user, reviewed writes, summaries and forgetting. | What was asked and which passages came back, with their sources and trust labels. | `hg_memory_items`, `hg_memory_chunks`, `hg_memory_acl`, `hg_memory_events`, `hg_memory_erasures` |
| `honeyguide-routing` | The model gateway for real models: catalog, policy, fallbacks, budgets, caches, the provider adapters and an optional gateway service. | The request and the answer of each model call, with the route: which models were considered, which answered, and why. | `hg_routing_spend` |
| `honeyguide-evals` | Suites, checks, pass rates, baselines, the gate, recorded runs as cases, judges and reviews by people. | Nothing during a run. It reads traces, and runs workflows as targets. | `hg_eval_reviews` |

The `honeyguide` package adds the command line on top of all six. Every table lives in the
same database, and `honeyguide db migrate` creates them. On Postgres they can live in a
schema of their own.

## The path of a call

A node never reaches the outside world directly. It asks the context, and the runtime
turns the request into a journaled call:

1. The runtime numbers the call and writes `call.started` with its input.
2. It looks in the journal for a result of the same call from an earlier attempt of this
   node. If there is one, that result is returned, and nothing is executed.
3. Otherwise the call is executed: a step runs, the model gateway answers, the action
   plane takes a proposal through its stages, or memory answers a query.
4. The runtime writes `call.completed` with the result, or `call.failed` with the error,
   and only then returns to the node.

Step 2 is what makes a run durable. A worker that executes an interrupted node again gets
every completed call answered from the journal, and continues where the first worker
stopped. It is also what makes a replay possible: a replay answers every call from a
recorded trace instead.

## Why one journal

Teams that run agents usually keep four records of the same run: the log of a durable
execution engine, an audit trail, the traces of an observability tool, and the datasets
of an evaluation tool. They drift apart, and none of them alone answers what happened.

In Honeyguide they are one record:

| Use | What it reads in the journal |
|---|---|
| Recovery after a crash | The results of the calls that completed, so they are not made again. |
| Audit | Who the run acted for, what each model was asked and answered, and every stage of every write with its policy decision and approval. |
| Debugging | The calls with their inputs, results and timings, and where two runs differ. |
| Evaluation | A recorded run becomes a case, and a replay checks today's code against it. |

## Trade-offs

Each of these choices has a cost: a library and not a server, one database for
everything, workers that poll, calls that run at least once, leases that fence writes
but not execution, and writes that are reconciled by reading the target.
[Design trade-offs](trade-offs.md) lists them with what each one gives and what it costs.

## Read on

- [Component interactions](components.md): how the packages connect, and what each one
  does in one run.
- [Execution journal](journal.md): what the record holds, how it is stored and replayed,
  with real report pages.
- [Execution lifecycle](lifecycle.md): the states of a run and what moves it between them.
- [Reliability guarantees](guarantees.md): what holds after a crash, and how it is tested.
- [Security model](security.md): tenants, identities, untrusted text and secrets.
- [Design trade-offs](trade-offs.md): the choices behind the design, and their costs.
- The design article,
  [Honeyguide: Architecture of a Reliable Agentic AI Framework](https://www.aggnr.com/honeyguide-agent-framework),
  explains the reasoning behind the design at more length.
