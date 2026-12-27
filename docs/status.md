# Status

This page describes Honeyguide 0.4.1, an early release: what is in it, what is not,
and the limits to know before you build on it. The rest of the documentation describes
only what is listed here as available.

## Capabilities at a glance

All five areas are in 0.4.1, in these packages: orchestration and durable execution in
`honeyguide-core` and `honeyguide-runtime`, safe actions in `honeyguide-actions`,
memory and retrieval in `honeyguide-context`, model routing in `honeyguide-routing`, and
evaluation and trace debugging in `honeyguide-evals`. The HTTP API, webhooks, the
approvals page and the governed MCP proxy are in `honeyguide.server`, part of the
`honeyguide` package.

| Area | Capability | In 0.4.1 | Tested against |
|---|---|---|---|
| Workflows | Graphs, typed state, steps, parallel branches, subgraphs | Yes | SQLite and Postgres |
| Workflows | Plain functions as nodes and steps | Yes | SQLite and Postgres, with crashes and time limits |
| Workflows | Recovery after a worker dies | Yes | Worker processes killed at crash points |
| Workflows | Timers, signals and waits for approval | Yes | SQLite and Postgres, with a fake clock |
| Workflows | Versions of a workflow, side by side | Yes | SQLite and Postgres |
| Workflows | An HTTP API for runs, with run events and webhooks | Yes | The service in process, on SQLite and Postgres |
| Workflows | Pruning the journal of runs that ended long ago | Yes | SQLite and Postgres |
| Agents | Tools, typed answers, budgets, handoffs, a supervisor | Yes | Scripted models |
| Agents | One agent without a graph, a model named by one string, plain functions as tools | Yes | Scripted models, and the provider adapters over mocked HTTP |
| Agents | Tools from MCP servers, with the write tools as actions | Yes | MCP servers in process and as subprocesses over stdio |
| Agents | A governed MCP proxy for any MCP client | Yes | The MCP SDK's client, in process, over streamable HTTP and over stdio |
| Agents | Workflows as tools of the MCP proxy | Yes | The MCP SDK's client, in process, over streamable HTTP and over stdio |
| Agents | The tools of a LangGraph or LangChain agent, and plain functions, behind the action plane | Yes | LangChain's `create_agent` on LangGraph with a scripted chat model, with crashes, on SQLite and Postgres; a nightly live test with Claude; LangGraph's development server and tools from an MCP server by hand |
| Agents | Answer checks that send a failed answer back to the model | Yes | Scripted models, with crashes |
| Agents | Hooks around model calls, and redaction of personal data | Yes | Scripted models, with crashes and retries |
| Safe actions | Actions, policy, approval, guards, a ledger | Yes | The simulated CRM, with injected failures and crashes on both sides of a write |
| Safe actions | Policy in Open Policy Agent | Yes | A stand-in OPA server |
| Safe actions | Policy in Cedar | Yes | The Cedar library |
| Safe actions | Approvals over HTTP, on a page and in Slack | Yes | The service in process; the page by hand in Chromium; a mocked Slack API |
| Safe actions | Salesforce connector, with its own tokens | Yes | A mocked Salesforce org; a nightly live test for a sandbox, when its secrets are set |
| Safe actions | Deletes, and writes that span records | Yes | The simulated CRM, with injected failures and crashes between writes; a mocked Salesforce org |
| Safe actions | A hash chain over the ledger, and a command that verifies it | Yes | SQLite and Postgres, with rows changed behind its back |
| Memory | Keyword and vector search, access lists, accounts | Yes | SQLite and Postgres |
| Memory | pgvector and an approximate index | Yes | Postgres with pgvector in CI |
| Memory | Row-level security | Yes, on the memory tables | Postgres, as a role that is not a superuser |
| Memory | Injection detection, review of writes, erasure | Yes | Planted instructions, SQLite and Postgres |
| Routing | Catalog, policy, fallback, budgets, caches | Yes | Scripted providers |
| Routing | The Claude adapter | Yes | The Anthropic SDK over recorded HTTP exchanges; a nightly live test with Claude Opus 5.5 |
| Routing | Claude on Amazon Bedrock and Vertex AI | Yes | The SDK's platform clients over mocked HTTP; a nightly live test for Bedrock, when its key is set |
| Routing | Gemini, through its OpenAI-compatible endpoint | Yes | Mocked HTTP; a nightly live test, when its key is set |
| Routing | Servers that speak the OpenAI chat format | Yes | A stand-in HTTP server |
| Routing | The gateway service, in Python | Yes | The service and its client, in process |
| Routing | A gateway service in Go | No | |
| Evaluation | Suites, checks, pass rates with intervals, a baseline and a gate | Yes | Scripted systems; the reference application's suites run in CI |
| Evaluation | Recorded runs as cases, replay, judges, reviews | Yes | Scripted models and judges |
| Evaluation | Live evals: a sample of production runs scored with a suite's checks | Yes | SQLite and Postgres, through the webhook dispatcher |
| Evaluation | Two versions compared on the same live traffic | No | |
| Operations | The `honeyguide` command line | Yes | Tests that drive the commands, on SQLite and Postgres |
| Operations | New projects from templates, `honeyguide new` | Yes | Each template's project runs its own tests in CI |
| Operations | Traces sent to an OpenTelemetry collector | Yes | A stand-in collector, over OTLP with HTTP and JSON |
| Operations | Packages on PyPI | Yes | `pip install honeyguide`; the release workflow uploads all seven with trusted publishing |
| Operations | Load tests | On one machine | Four workers and one Postgres database on four cores, with workers killed under load: [Load tests](deployment/load-tests.md) |
| Operations | Use in production | No | |

"Scripted" means the test decides what a model or a provider answers. Nothing in the tests
that run on every commit calls a live service. The live tests in `tests/live` call the
model APIs and a Salesforce sandbox every night, for each service whose key is set as a
secret of the repository, and are skipped everywhere else. The Claude API is the only one
with a key so far: the live tests for OpenAI, Gemini, Amazon Bedrock and Salesforce have
not been run.

## In this release

Everything in this list has tests that run in CI. Everything that touches the database
is tested on SQLite and on Postgres.

**Workflows.** Typed state with reducers, function nodes, agents and subgraphs as nodes,
edges, joins, conditional routing, routing from inside a node, fan-out over a list,
typed handoffs, and ready-made sequential, parallel and supervisor shapes.

**Durable execution.** A journal in Postgres or SQLite, a checkpoint after every step,
and resume after a worker dies. `Runtime.open()` with no database keeps the journal in a
SQLite file and creates its tables, so a durable run needs no set-up step. Completed calls are not repeated. Workers with leases
and heartbeats. A worker that lost its lease cannot write. Retries with backoff for
transient failures. A node may start several calls side by side, and each is made once.

**Waiting.** Timers and signals that pause a run without holding a worker, with deadlines
that survive restarts. Signals can be de-duplicated.

**Operating runs.** Idempotent start, cancel, retry, priorities, delayed start, fair
claiming across tenants with per-tenant concurrency limits, tenant isolation on every
read.

**Over HTTP.** An ASGI service, `api_app`, served by `honeyguide serve`: start, read,
signal, cancel and retry runs, publish events, and follow a run's journal as server-sent
events that resume after a broken connection. Keys belong to a tenant and a principal, and
a front end that signs its users in can act for them.

**Webhooks.** Signed notifications when a run ends and when an approval is asked for or
decided, found by reading the database so that every worker's runs are seen, recorded
before they are sent, and sent again for about a day until the receiver accepts them.

**Retention.** `honeyguide prune` deletes the journal of runs that ended before a time you
give, never a run tagged `legal_hold`, and the action ledger only after a time of its own.

**Bounds.** Budgets for iterations, time, tokens, cost and tool calls on agents, graphs
and runs, and a step limit on every graph.

**Triggers.** Application events with de-duplication, and schedules by interval or cron.

**Versions.** Runs pinned to the workflow version they started with, several versions
registered side by side, explicit migration of a paused run, and detection of code that
changed without a new version number.

**Agents.** A bounded model loop with validated tool calls, typed answers, typed
handoffs between agents, versioned prompts, and trust labels on every piece of data that
enters a model's context. One agent runs without a graph with `Agent.run` or `run_sync`,
a model can be named by one string such as `anthropic:claude-opus-5-5`, and a tool can be
a plain function.

**Text from outside.** Labels follow data from a tool, a lookup or memory through the
state into every proposal. A quarantine block and a constrained handoff let such text
inform a change without reaching it: only values of a declared type get out.

**Traces and replay.** The journal as a trace with calls, visits, usage and
OpenTelemetry spans, sent to an OpenTelemetry collector as each run ends when
`OTEL_EXPORTER_OTLP_ENDPOINT` is set. Recorded replay, partial replay, forking a run at one
call, and comparing two traces.

**MCP.** An agent uses an MCP server's read tools as its tools, and its write tools as
actions. The governed MCP proxy serves the tools of MCP servers to any MCP client, over
stdio or streamable HTTP: reads pass through, writes are decided by policy, approved by a
person when policy asks, and sent once even when the client sends them again.

**Tools of other frameworks.** `SafeActions` puts plain functions and LangChain tools
behind the action plane, for an agent on LangGraph, LangChain or no framework at all. A
LangGraph graph can pause while a call waits for a person, and the same tool call run
again after an interrupt or a crash gets its first answer.

**Actions.** Typed actions with a field allowlist, a risk class and business rules,
proposed from a node, from an agent or from code outside a workflow. Every proposal is
validated and previewed as an exact field-level change.

**Policy.** Rules in Python, Open Policy Agent or Cedar, with a conservative default.
Policy sees the change, the risk, how much was changed recently and where the data
behind the proposal came from. Policy engines fail closed.

**Approval.** A person approves one exact change. Quorums, delegation, batches, timeouts
that expire or escalate, and a run that pauses without a worker while it waits. An
approval does not carry over to a record that has changed. People decide through the
API, on a page served at `/inbox`, in Slack, or on the command line.

**Safe execution.** A ledger with one row per action, idempotency keys, conditional
writes, read-back verification, and reconciliation of a write whose outcome is unknown.
A worker that dies during a write does not cause a second write. Compensation undoes a
write as a new governed action.

**Guards.** Kill switches by tenant, connector, workflow and action, blast-radius caps,
a rate limit, a circuit breaker per connector, and shadow mode.

**The simulated CRM.** A system of record on the same database, with versions,
idempotency keys, an audit log and faults that can be injected. It is what the examples
and the tests write to.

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
the runtime whether to retry, to pause the run or to stop it. A run stays on the model it
started with.

**Cost of models.** Budgets per tenant and per workflow in money or tokens, a spend
ledger in memory or in the database, cascades that ask a small model first, rules that
answer without a model, an exact cache and a semantic cache.

**Model output.** Answers checked against a JSON Schema and against checks of your own,
with fallback to another model when an answer is not accepted. Measured pass rates per
model and task type as a score and as a floor, used with their confidence interval.

**Providers.** Adapters for Claude, on the Claude API or through Amazon Bedrock and
Vertex AI, and for servers that speak the OpenAI chat format, which covers OpenAI and
Gemini, a scripted provider, and a one-method interface for an adapter of your own.
Streaming and embeddings. The gateway in-process or as an HTTP service, configured in
Python or from a TOML, JSON or YAML file.

**Evaluation.** Suites of cases in Python or in YAML, run against a workflow, one model
or any function, every case several times. Checks that need no model on the answer, the
path, the tools, the writes and the cost, and checks of your own. Pass rates with
confidence intervals, a baseline in the repository, and a gate that refuses a change
which makes a case worse by more than chance explains.

**Recorded runs as cases.** The trace of a run becomes an eval case that is answered from
the recording, or that asks the models again on the recorded evidence.

**Judges, people and attacks.** A model as a judge with calibration against decisions of
people, a review queue for checks that ask a person, and helpers that plant injected
instructions in what a run reads, with a model that obeys all of them.

**Results for routing.** Pass counts per model and task type from eval results go into
the quality store that model routing decides on.

**Pages to look at.** The result of a suite, one run, and two runs side by side, each as
a single HTML file.

**The command line.** The `honeyguide` command creates the tables, starts runs and
workers, serves the HTTP API and the MCP proxy, lists and steers runs, sends signals,
decides approvals, sets kill switches, exports, shows and compares traces, replays a
recorded run on today's code, prunes what ended long ago, and runs, gates and reports
eval suites. The [commands page](guides/commands.md) has every command.

**Testing.** A scripted model, a scripted model provider, a fake clock, crash points that
can kill a real process, a simulated CRM that fails on request, a memory fixture, and
pytest fixtures for all of them.

**The reference application.** Lead assignment against a simulated CRM, in
`examples/lead-assignment`: two agents and the code between them qualify an inbound lead
and give it an owner, with governed writes, memory, model routing, an evaluation suite
with a baseline, and tests that crash a run at six points and resume it. Its models are
scripted, so it runs without a key. The [examples page](examples/lead-assignment.md)
walks through it.

**Contracts.** Five [RFCs](rfcs/index.md) fix the records that other code and stored
data depend on: actions, handoffs, workflow state, the trace and the evaluation records.
Each has example files that the tests check against the code.

## New in 0.4.1

This release, of 27 December 2026, fixes the safe tools that came with 0.4.0. **Upgrade if you
use `SafeActions`**: in some cases 0.4.0 could make a call twice, or make it with another tool of
the same name. The fixes come from a second review and from using the drop-in harder: slow and
parallel calls, lost answers, crashed, forked and exiting processes, odd arguments and answers,
tools loaded from an MCP server, and LangGraph's development server.

What is different to use: a tool may take as long as it takes, functions run in the thread or on
the event loop they belong to, what a tool raises says whether its call was made, and tools that
could not be governed safely are refused when they are wrapped.
[Use with LangGraph and LangChain](guides/langgraph.md) describes it, and the
[changelog](project/changelog.md) lists the fixes and what to look at before you upgrade.

## New in 0.4.0

These came in 0.4.0, on 26 December 2026.

**Safe tools for the agent you have.** `SafeActions` puts plain Python functions and
LangChain tools behind the action plane, for an agent that runs on LangGraph, LangChain or
no framework at all: policy decides, a person approves the exact call, the call is made
once, and the ledger records it. In a LangGraph agent, a call that waits for a person can
pause the graph, and the same tool call run again after an interrupt or a crash gets its
first answer. [Use with LangGraph and LangChain](guides/langgraph.md) shows it. It is
tested with LangChain's `create_agent` on LangGraph, with a scripted chat model, on SQLite
and Postgres.

Fixes from a review of the whole code base and from harder tests: worker processes killed,
frozen and cut off from the database at random moments, the HTTP service stopped the way
systemd and Docker stop it, and the test suite run with the oldest supported versions of
every dependency. The ones that matter most: a run no longer hangs when the connection to
the database breaks at the wrong moment, a run that kills every worker that takes it up
fails after five of them, a Salesforce write is not sent again when only the read after it
fails, webhooks are not lost or held up by a receiver that is down, and the evaluation gate
no longer passes a result in which nothing was tested. The
[changelog](project/changelog.md) lists them all, and what to look at before you upgrade.

## New in 0.3.0

These came in 0.3.0, on 20 December 2026. The
[changelog](project/changelog.md) has the details. Each has tests that run in CI, on
SQLite and on Postgres where it touches the database.

**Plain functions.** A node or a step may be a plain function instead of an `async def`.
It runs in a worker thread, calls the context without `await`, and is journaled and
resumed like an async one. See [Plain functions](guides/workflows.md#plain-functions).

**New projects.** `honeyguide new PATH` writes a project to start from: an agent, a
workflow, or a workflow that writes to a system through the action plane, each with its
tests. See [the command](guides/commands.md#new).

**Answer checks.** An agent's answer can be checked by code of your own, and a failed
check goes back to the model with what was wrong, a set number of times, before the run
stops or goes to a person. See [Answer checks](guides/agents.md#answer-checks).

**A ledger that shows changes.** With a key set, every entry of the action ledger is
chained to the one before it with an HMAC, and `honeyguide ledger verify` finds an entry
that was changed, removed or added afterwards. See
[The ledger's hash chain](guides/write-back.md#the-ledgers-hash-chain).

**Workflows as tools.** The governed MCP proxy can serve workflows of your own as tools:
each call is a durable run, and a call sent again joins the run it started. See
[Your workflows as tools](guides/mcp.md#your-workflows-as-tools).

**Deletes and several writes.** An action can delete a record, with an approval by
default, and one action can write up to 50 records of one system in order, each once,
after one approval. See [Deletes](guides/write-back.md#deletes) and
[Several writes in one action](guides/write-back.md#several-writes-in-one-action).

**Hooks around model calls.** Code of your own sees each model request before it is
sent and each answer before the node gets it. `RedactPII` replaces e-mail addresses,
phone numbers and US social security numbers with placeholders and puts the values back
in the answer. See [Hooks around model calls](guides/agents.md#hooks-around-model-calls).

**Live evals.** A sample of the runs that end in production is scored with the checks of
an eval suite, after personal data is masked, and `honeyguide eval live` shows each
workflow version's pass rate. See [Evals on live traffic](guides/evals.md#evals-on-live-traffic).

## Not available yet

The [roadmap](project/roadmap.md) says which of these come next.

**More model providers.** There are adapters for Claude, also through Amazon Bedrock and
Vertex AI, and for servers that speak the OpenAI chat format, which covers OpenAI and
Gemini. Another API, such as Bedrock's Converse API for other models, needs an
[adapter of your own](guides/routing.md#your-own-adapter).

**A gateway service in Go.** The [gateway service](guides/routing.md#the-gateway-service)
in the repository is written in Python. A Go service for deployments with many workers is
planned for a later release.

**More connectors.** There is one connector to a system of record, for Salesforce's REST
API (`honeyguide.actions.SalesforceConnector`): conditional updates, writes that are
stamped with their idempotency key, per-tenant credentials with tokens from the client
credentials flow, and the org's API allowance. It is tested against a mocked org that
answers the way Salesforce's REST API documentation describes, and a live test runs it
against a sandbox when the repository has the sandbox's secrets. The tools of an MCP server
reach many more systems, as calls the plane governs but cannot read back. For another
system you implement the [connector interface](guides/write-back.md#connectors).

**A screen for runs and reviews.** Approvals have a page. Runs are read through the API
and the command line, or as single HTML files, and reviews of memory writes are an API.
There is no web screen for either.

**Adapters for other agent frameworks.** Safe actions and evaluation can be called
from code outside a Honeyguide workflow, and an agent that calls tools over MCP can go
through the governed proxy, and `SafeActions` puts LangChain and LangGraph tools behind
the action plane. Ready-made drop-ins for Pydantic AI and the OpenAI Agents SDK are
planned and are not in this release.

**Other stores for the journal.** The journal lives in Postgres or SQLite. There is no
backend on another durable execution engine such as Temporal or DBOS.

**Resources and prompts of MCP servers.** Agents and the proxy use the servers' tools
only.

**Images and streaming in a workflow.** A model request carries text and data, and a
node gets a complete answer. The router can stream to code that calls it directly.

**Comparing versions on live traffic.** Live evals score a sample of production runs,
version by version. Nothing sends one request to two versions to compare them, and no
alert fires when a pass rate drops.

**Pruning on a schedule.** `honeyguide prune` deletes what ended long ago when it is run.
The worker does not prune on its own, so run the command from a scheduler.

## Known limits

0.4.1 is an early release. Its tests check correctness on SQLite and Postgres, with killed
workers, injected failures and planted instructions. It has been load-tested on one
machine, as [Load tests](deployment/load-tests.md) describes, and it has not run in
production yet. Each guide ends with the limits of its area. The ones that matter most:

| Area | Limit | More |
|---|---|---|
| Durable execution | A step or tool that was in flight when its worker died runs again. A governed write is checked against the target before it is sent again. | [Workflows](guides/workflows.md#limits) |
| Durable execution | Workers look at the queue about every 50 ms by default. Nothing wakes them sooner. | [Workflows](guides/workflows.md#limits) |
| Durable execution | Under load on one machine with four cores, the framework added 11 to 22 ms per step at the median and 21 to 65 ms at the 95th percentile, more than the 10 ms it aims for. | [Load tests](deployment/load-tests.md#where-the-time-goes) |
| Durable execution | Only single calls may run side by side in a node. Chains of calls belong in nodes of their own. | [Workflows](guides/workflows.md#calls-side-by-side) |
| Agents | Trust labels are kept per node visit, not per value. That errs on the side of asking a person. | [Agents](guides/agents.md#limits) |
| Agents | What leaves a quarantine block or crosses a constrained handoff is checked for its shape, not for its truth. | [Safe actions](guides/write-back.md#constrained-values) |
| Safe actions | The Salesforce connector is tested against a mocked org on every commit. Its live test needs a sandbox's secrets. | [Safe actions](guides/write-back.md#limits) |
| Safe actions | A write tool of an MCP server is a call: the plane cannot preview or read back what it changed, and a call cut off goes to a person. | [MCP](guides/mcp.md#limits) |
| Safe actions | The governed MCP proxy has been tested with the MCP SDK's client, not yet with Claude Desktop, Claude Code or Cursor themselves. | [MCP](guides/mcp.md#limits) |
| Operations | The HTTP API checks fixed keys and has no rate limit of its own. Slack approvals are tested against a mocked Slack API. | [HTTP API](guides/server.md#limits) |
| Safe actions | On a target without idempotency keys, a program cannot find out every outcome of a write. Such an action ends as `needs_human`. | [Safe actions](guides/write-back.md#limits) |
| Safe actions | The write rate limit and the circuit breaker are per process. Kill switches and blast-radius caps hold across processes. | [Safe actions](guides/write-back.md#limits) |
| Memory | The default embedder compares wording, not meaning. Use an embedding model in production. | [Memory](guides/memory.md#limits) |
| Memory | Row-level security in Postgres covers the memory tables. The other tables rely on the tenant filter that every query carries. | [Memory](guides/memory.md#who-can-read-what) |
| Model routing | Health, cool-downs and caches live in one process. The gateway service is the way to share them. | [Routing](guides/routing.md#limits) |
| Model routing | On every commit the adapters for model APIs are tested against recorded exchanges. Only the live tests with Claude run every night: those for OpenAI, Gemini and Amazon Bedrock have no key yet, and there is none for Claude on Vertex AI. | [Model providers](guides/real-models.md) |
| Evaluation | The gate can only see what the number of attempts allows. A small fall in a pass rate needs many attempts to show. | [Evaluation](guides/evals.md#limits) |
| Evaluation | Live evals do not ask people and do not alert, and their scores stay until you delete them. | [Evaluation](guides/evals.md#limits) |

## Compatibility

Honeyguide needs Python 3.11 or newer. It is tested on Linux, on Python 3.11 and 3.13, on
SQLite and on Postgres 16 with pgvector.

Honeyguide follows [semantic versioning](https://semver.org/). Before 1.0, a minor
version may change a public interface, and the
[changelog](https://github.com/agncrow/honeyguide/blob/main/CHANGELOG.md) says so when
one does. The records described in the [RFCs](rfcs/index.md) follow the stability rules
given there. `honeyguide db migrate` creates the tables and upgrades them from an
earlier version.
