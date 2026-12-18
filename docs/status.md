# Status

Honeyguide is being built in the open, and its first release, 0.1.0, is not out yet. This
page says what is in the repository today. The rest of the documentation describes only
what is listed here as available.

## The five areas

| Area | Package | Status |
|---|---|---|
| Orchestration and durable execution | `honeyguide-core`, `honeyguide-runtime` | Available on `main` |
| Governed write-back | `honeyguide-actions` | Available on `main` |
| Memory and retrieval | `honeyguide-context` | Available on `main` |
| Model routing | `honeyguide-routing` | Available on `main` |
| Evaluation and trace debugging | `honeyguide-evals` | On `main`, its guide is being written |

## Available today

Everything in this list has tests that run in CI. Everything that touches the database
is tested on SQLite and on Postgres.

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

**Actions.** Typed actions with a field allowlist, a risk class and business rules,
proposed from a node, from an agent or from code outside a workflow. Every proposal is
validated and previewed as an exact field-level change.

**Policy.** Rules in Python, Open Policy Agent or Cedar, with a conservative default.
Policy sees the change, the risk, how much was changed recently and where the data
behind the proposal came from. Policy engines fail closed.

**Approval.** A person approves one exact change. Quorums, delegation, batches, timeouts
that expire or escalate, and a run that parks without a worker while it waits. An
approval does not carry over to a record that has changed.

**Safe execution.** A ledger with one row per action, idempotency keys, conditional
writes, read-back verification, and reconciliation of a write whose outcome is unknown.
A worker that dies during a write does not cause a second write. Compensation undoes a
write as a new governed action.

**Guards.** Kill switches by tenant, connector, workflow and action, blast-radius caps,
a rate limit, a circuit breaker per connector, and shadow mode.

**The simulated CRM.** A system of record on the same database, with versions,
idempotency keys, an audit log and faults that can be injected. It is the only connector
in the repository today.

**Retrieval.** Memory on the same database as the journal. Keyword and vector search
merged into one ranking, an optional reranker, de-duplication and a token budget. Full
text search and pgvector on Postgres. Live lookups in a system of record and playbook
files in the same query. Every retrieval is one journaled call.

**Access to memory.** Filters for tenant, access list, account and trust that are part
of the search itself, and row-level security on Postgres.

**Memory writes.** Writes from a node as proposals: validated, scanned for injected
instructions, decided by a write policy, stored as versions, attributed to the run and
step, and stored once when a worker dies. A review queue for writes that are held back,
revert, and an audit trail.

**Provenance in memory.** Every item keeps the trust label it was stored with. Retrieved
text carries its label into the run, and from there into the policy decision about the
next write.

**Fresh and forgotten.** Precomputed summaries with a time to live and invalidation,
finished runs as episodes, erasure of everything about one person, retention per layer.

**Choosing a model.** A router as the runtime's model gateway, over a catalog that you
own. Hard filters for tenant rules, data residency, privacy, capabilities, context size,
a quality floor and the remaining budget, then a score of quality, cost, latency and
reliability. Every response says how it was routed, and the same explanation is
available without a call.

**When providers fail.** Fallback to the next model, cool-downs after rate limits, a
circuit breaker per model, timeouts, and hedging of slow interactive calls. Errors tell
the runtime whether to retry, to park the run or to stop it. A run stays on the model it
started with.

**Cost of models.** Budgets per tenant and per workflow in money or tokens, a spend
ledger in memory or in the database, cascades that ask a small model first, rules that
answer without a model, an exact cache and a semantic cache.

**Model output.** Answers checked against a JSON Schema and against checks of your own,
with fallback to another model when an answer is not accepted. Measured pass rates per
model and task type as a score and as a floor, used with their confidence interval.

**Providers.** Adapters for the Claude API and for servers that speak the OpenAI chat
format, a scripted provider, and a one-method interface for an adapter of your own.
Streaming and embeddings. The gateway in-process or as an HTTP service, configured in
Python or from a TOML, JSON or YAML file.

**Testing.** A scripted model, a scripted model provider, a fake clock, crash points that
can kill a real process, a simulated CRM that fails on request, a memory fixture, and
pytest fixtures for all of them.

**The reference application.** Lead assignment against a simulated CRM, in
`examples/lead-assignment`: two agents and the code between them qualify an inbound lead
and give it an owner, with governed writes, memory, model routing, an evaluation suite
with a baseline, and tests that crash a run at six points and resume it. Its models are
scripted, so it runs without a key. The [examples page](examples.md#reference-application) says how to
run it. A full walkthrough is being written.

## Not available yet

**More model providers.** There are adapters for the Claude API and for servers that
speak the OpenAI chat format. Both are tested against recorded HTTP exchanges, not
against the live services. Another API needs an
[adapter of your own](guides/routing.md#your-own-adapter).

**A gateway service in Go.** The [gateway service](guides/routing.md#the-gateway-service)
in the repository is written in Python. A Go service for deployments with many workers is
planned for a later release.

**More connectors.** There is one connector to a real system, for Salesforce's REST API
(`honeyguide.actions.SalesforceConnector`): conditional updates, writes that are stamped
with their idempotency key, per-tenant credentials and the org's API allowance. It is
tested against a mocked org that answers the way Salesforce's REST API documentation
describes, not against a live org. For another system you implement the
[connector interface](guides/write-back.md#connectors).

**A screen for approvals and reviews.** Approvals of writes and reviews of memory are
APIs. An application builds its own inbox on them.

**A guide to evaluation.** The evaluation package is on `main` with its tests: suites of
cases, checks, repeated runs with statistics, a gate against a baseline, recorded runs as
cases, judges, reviews by people, attacks, and pages that show a result, a run and the
difference between two runs. Its guide and its reference pages are being written, so the
rest of this documentation does not describe it yet.

**A guide to the command line tool.** The `honeyguide` command starts runs and workers
(`honeyguide run`, `honeyguide worker`), lists and steers runs (`honeyguide runs`,
`honeyguide signal`), decides approvals (`honeyguide approvals`), sets kill switches
(`honeyguide kill-switch`), replays a recorded run on today's code (`honeyguide replay`),
exports, shows and compares traces (`honeyguide trace`), runs evaluation suites
(`honeyguide eval`) and creates the tables (`honeyguide db migrate`). Every command
explains itself with `--help`. Its page in this documentation is being written.

**Packages on PyPI.** Until 0.1.0 is released, install from the repository as described
in [Getting started](getting-started.md#install).

## Compatibility

Honeyguide needs Python 3.11 or newer. It is tested on Python 3.11 and 3.13, on SQLite
and on Postgres 16 with pgvector.

Before 0.1.0, anything may change without notice, including the database schema.
