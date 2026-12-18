# Changelog

All notable changes to Honeyguide are recorded here. The project follows
[semantic versioning](https://semver.org/); before 1.0, minor versions may change public
interfaces.

## Unreleased

### Added

- `Agent.run` and `Agent.run_sync` run one agent on a text without a graph or a database
  of your own, and return an `AgentResult` with the status, the typed output, the reason
  when there is no answer, and the trace.
- A model can be named by one string, `anthropic:<model>` or `openai:<model>`, in
  `Agent(model=...)`, `Runtime(db, model=...)` and `Router.for_model(...)`. A request can
  name a catalog's model as `provider:name`.
- A plain function can be a tool, with or without `@tool`. A function that is not async
  runs in a worker thread.

### Documentation

- The site is organised around learning it: Getting started (installation, a
  five-minute quickstart, a first agent, core concepts), tutorials with a learning path,
  user guides, architecture (system overview, component interactions, execution journal,
  execution lifecycle, reliability guarantees, security model, design trade-offs),
  deployment, examples as a gallery, and a project section with an FAQ, this changelog
  and how to get help.
- Installation says how to install from wheels built from the repository until the
  packages are on PyPI, and which extra each provider needs.
- The first agent is shown as a whole script for a scripted model, Claude, OpenAI and a
  model on your own machine. Each script runs in CI with a scripted model in place of
  the provider.
- The reliability guarantees separate owning a run, committing to its journal and
  running its code, and say for each kind of target what a write to another system can
  promise. Budgets in money say that they need prices in the catalog.
- New guides for model providers, organised by provider, and for debugging and tracing,
  with screenshots and published pages of real runs and of an eval suite.
- New examples: `quickstart/first_agent.py`, `providers/first_agent_*.py`,
  `routing/real_model.py` and `evals/evaluate_an_agent.py`.
- The README starts with an agent example and says where to ask questions, report bugs
  and request features. There is an issue form for feature requests.

### Fixes

- The worker in `docker-compose.yml` ran a command that does not exist. It now creates
  the tables and starts the worker.
- `honeyguide trace export` says "1 call" instead of "1 calls".

## 0.1.0 - 2026-12-18

The first release. Honeyguide is a framework for AI agents that change live systems:
durable orchestration, governed write-back, memory and retrieval, model routing, and
evaluation, all on one journal in Postgres.

- [Documentation](https://agncrow.github.io/honeyguide/)
- [Status](https://agncrow.github.io/honeyguide/status/): what is in this release, what
  is not, and the known limits

### Orchestration and durable execution

Packages `honeyguide-core` and `honeyguide-runtime`.

- Workflows as graphs over a typed state: function nodes, agents and subgraphs, joins,
  conditional routing, fan-out over a list and typed handoffs.
- A journal in Postgres or SQLite with a checkpoint after every step. A run resumes
  after its worker dies, and completed calls are not repeated.
- Timers, signals and approvals that park a run without holding a worker.
- Workers with leases, fair claiming across tenants, budgets, triggers, schedules, and
  several versions of a workflow side by side.
- Agents: a bounded model loop with validated tool calls, typed answers, and trust
  labels on everything that enters a model's context.
- Traces with OpenTelemetry spans, recorded replay, and forking a run at one call.

### Governed write-back

Package `honeyguide-actions`.

- Typed actions with a field allowlist and a risk class. Every proposal is validated and
  previewed as an exact field-level change.
- Policy in Python, Open Policy Agent or Cedar. It sees the change, its risk, how much
  was changed recently and where the data behind the proposal came from.
- Approval of one exact change by a person, with quorums, delegation and timeouts.
- A ledger with idempotency keys, conditional writes, read-back verification and
  reconciliation. A worker that dies during a write does not cause a second write.
- Kill switches, blast-radius caps, a rate limit, circuit breakers and shadow mode.
- A simulated CRM for tests and examples, and a connector for Salesforce's REST API.

### Memory and retrieval

Package `honeyguide-context`.

- Keyword and vector search merged into one ranking, on the same database as the
  journal, with a token budget and an optional reranker.
- Filters for tenant, access list and trust inside the search, and row-level security on
  Postgres.
- Writes to memory as governed proposals, with versions, a review queue and an audit
  trail.
- Precomputed summaries, episodes, retention, and erasure of everything about one
  person.

### Model routing

Package `honeyguide-routing`.

- A router over a catalog that you own: hard filters, then a score of quality, cost,
  latency and reliability, with an explanation for every decision.
- Fallbacks, cool-downs, circuit breakers, hedging, budgets, cascades and caches.
- Adapters for the Claude API and for servers that speak the OpenAI chat format, in
  process or as an HTTP gateway service.

### Evaluation and trace debugging

Package `honeyguide-evals`.

- Suites of cases in Python or YAML, run several times against a workflow, one model or
  any function, with pass rates and confidence intervals.
- A baseline in the repository, and a gate for CI that refuses a change which makes a
  case worse by more than chance explains.
- Recorded runs as cases, a model as a judge with calibration, a review queue for
  people, and helpers that plant injected instructions.
- HTML pages for the result of a suite, one run, and two runs side by side.

### Also in this release

- The `honeyguide` command line, in the package `honeyguide`: tables, runs, workers,
  signals, approvals, kill switches, traces, replay and eval suites.
- Tools for tests: a scripted model, a fake clock, crash points that can kill a real
  process, and pytest fixtures.
- A reference application in `examples/lead-assignment`: lead assignment against a
  simulated CRM.
- Five RFCs that fix the record contracts.

### Install

The packages are not on PyPI yet. Clone the repository and run `uv sync`, as
[Getting started](https://agncrow.github.io/honeyguide/getting-started/) describes. Or
download the wheels attached to this release into a folder and run
`pip install --find-links <folder> honeyguide==0.1.0`.

Honeyguide needs Python 3.11 or newer. It is tested on Linux, on Python 3.11 and 3.13, on
SQLite and on Postgres 16 with pgvector.
