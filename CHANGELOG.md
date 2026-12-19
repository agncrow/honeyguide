# Changelog

All notable changes to Honeyguide are recorded here. The project follows
[semantic versioning](https://semver.org/); before 1.0, minor versions may change public
interfaces.

## 0.1.2 - 2026-12-19

### Less time per step

On the load-test machine, the framework's time per step with 500 runs open fell from 209
to 14 ms at the median, while the machine was 36% busy instead of 83%, and four workers
with one Postgres database carried 307 runs a second with 1,000 runs open, where 0.1.1
managed about 130 at most. The
[load tests](https://agncrow.github.io/honeyguide/deployment/load-tests/) page has the
figures before and after.

- On Postgres, the writes that the runs of one worker make at the same moment share one
  round trip and one commit. Each write still checks its own run's lease: a write whose
  lease is gone, or whose value the database refuses, fails alone.
- `run.started`, `superstep.started` and `node.started` are written with the run's next
  write, or 50 ms later, and keep the time they happened. A run that ends writes its last
  events and its result in one statement, and a checkpoint is one statement too.
- A statement outside a transaction is sent without `BEGIN` and `COMMIT`, and a
  connection goes back to the pool without a reset of its session. Pass
  `reset_connections=True` to `connect` if your own code uses `SET`, `LISTEN` or
  session-level advisory locks on the same database.
- `Database.fetch_many(sql, params)` runs a statement once for each set of parameters,
  all or nothing, in one round trip on Postgres.
- Workers look at the queue about every 50 ms instead of every 500 ms, at slightly random
  moments, and take at most 8 runs at each look (`claim_batch=`, `--claim-batch`), so
  runs that start together spread over the workers instead of moving in step in one of
  them. An idle worker thus looks at the queue about 20 times a second; in the load
  tests, four idle workers kept 2% of a core of Postgres busy. `--poll-interval 0.5`
  restores the old pace.
- A look at the queue counts the executing runs only of tenants that have a concurrency
  limit. Runs whose worker died are looked for every 5 seconds or so, a sixth of the
  lease, because that look reads every running run; they are then taken over a batch at
  a time.
- A heartbeat locks a worker's runs in the order shared writes lock them, so the two
  cannot deadlock.
- Smaller savings: SQL texts are converted once, the JSON schema of a model is built once
  per class, and JSON values that are already plain are not walked again.

## 0.1.1 - 2026-12-19

### A durable run with nothing to set up

- `Runtime.open()` without a URL keeps runs in the SQLite file `honeyguide.db` in the
  current folder, or in the database that `HONEYGUIDE_DATABASE_URL` names.
- `Runtime.open()` creates or upgrades the tables of a SQLite database as it opens it.
  A Postgres database is migrated when `migrate=True` is passed, and `migrate=False`
  leaves SQLite alone.
- `scope=` is optional in `start`, `run`, `list_runs`, `publish` and `schedule`. A run
  started without one belongs to the tenant `default` and acts for the service principal
  `system`. `RuntimeSettings(default_tenant=None)` makes the scope required.
- The command line uses `honeyguide.db` in the current folder when no database is named,
  and the tenant `default` for `run`, `runs list` and the `approvals` commands when
  `--tenant` is left out.
- A query on a database that was never migrated fails with an error that names the
  missing table and says to run `honeyguide db migrate`.
- A workflow whose code changed without a new version is reported only while runs of
  that version have not finished, so editing a workflow and running it again no longer
  prints a warning.

### Documentation and examples

- A crash demo, `examples/crash-demo/crash_demo.py`, that runs after
  `pip install honeyguide` with no clone, database server or API key. A worker is
  killed after the payments API made a refund and before its answer arrived; a second
  worker finishes the run from the journal without calling the model again and without
  refunding twice.
- Versioned documentation: a version of the site for each release and one for `main`,
  with a version menu in the header. The addresses the site had before keep working.
- A [roadmap](https://agncrow.github.io/honeyguide/project/roadmap/) page.

### Packaging

- The PyPI page of every package has the Honeyguide logo, a longer description, install
  commands, an example and links to its guide and API reference. The examples on the
  pages of `honeyguide-core`, `honeyguide-runtime` and `honeyguide-actions` are complete
  programs that need no server and no key.
- Project links on PyPI for the documentation, the API reference, the source, the
  changelog, issues and the security policy, all in the repository or on its
  documentation site.
- Summaries, keywords and classifiers that describe each package.

### Load tests

- A load test in `scripts/loadtest/`: many runs at once on several worker processes and
  one Postgres database, with scripted models that take a set time, workers killed on
  request, and figures for throughput, latency, the framework's time per step and the
  database. The results, up to 5,000 runs at once on one machine, are on the
  [load tests](https://agncrow.github.io/honeyguide/deployment/load-tests/) page.

### Fixes

- A worker no longer stops a run without handing it back. A run claimed while the
  worker's heartbeat was in flight could be taken for lost: the worker stopped executing
  it but went on renewing its lease, so no other worker took it over and it stayed
  `running`. A heartbeat now judges only the runs the worker held when it was sent, and
  a worker hands back every run it stops.
- A run resumed on Postgres no longer fails with `NonDeterminismError` when a node builds
  a string from a dict, for example with `json.dumps`. Postgres does not keep the order of
  the keys in JSON, so the dict came back from the database with its keys in another
  order. Nodes now get the state and the results of calls with the keys of every dict
  sorted, the first time they run and after a resume.
- Checking a value against a JSON schema no longer raises when a keyword of the schema
  has a value of the wrong shape, such as `"enum": null`. Such a keyword is ignored, as an
  unknown keyword is.

## 0.1.0 - 2026-12-18

The first release. Honeyguide is a framework for AI agents that change live systems:
durable orchestration, safe actions, memory and retrieval, model routing, and
evaluation, all on one runtime and one journal in Postgres.

```bash
pip install honeyguide
```

- [Documentation](https://agncrow.github.io/honeyguide/)
- [Status](https://agncrow.github.io/honeyguide/status/): what is in this release, what
  is not, and the known limits

### Orchestration and durable execution

Packages `honeyguide-core` and `honeyguide-runtime`.

- Workflows as graphs over a typed state: function nodes, agents and subgraphs, joins,
  conditional routing, fan-out over a list and typed handoffs.
- A journal in Postgres or SQLite with a checkpoint after every step. A run resumes
  after its worker dies, and completed calls are not repeated.
- Timers, signals and approvals that pause a run without holding a worker.
- Workers with leases, fair claiming across tenants, budgets, triggers, schedules, and
  several versions of a workflow side by side.
- Agents: a bounded loop of model calls and tool calls with validated arguments, typed
  answers, and trust labels on everything that enters a model's context. A plain
  function can be a tool; one that is not async runs in a worker thread.
- `Agent.run` and `Agent.run_sync` run one agent on a text without a graph or a database
  of your own, and return an `AgentResult` with the status, the typed output, the reason
  when there is no answer, and the trace.
- Traces with OpenTelemetry spans, recorded replay, and forking a run at one call.

### Safe actions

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
- A model can be named by one string, `anthropic:<model>` or `openai:<model>`, in
  `Agent(model=...)`, `Runtime(db, model=...)` and `Router.for_model(...)`.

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
- Documentation with a quickstart, a first agent for a scripted model, Claude, OpenAI
  and a model on your own machine, tutorials with a learning path, guides for each area
  and for model providers, the architecture with its reliability guarantees, security
  model and trade-offs, deployment, a gallery of examples whose output is checked in CI,
  and published pages of real runs.

### Install

```bash
pip install honeyguide              # every package and the honeyguide command
pip install "honeyguide[postgres]"  # with the Postgres driver
pip install "honeyguide[all]"       # with Postgres, Cedar and the Claude SDK
```

Each area is also a package of its own: `honeyguide-core`, `honeyguide-runtime`,
`honeyguide-actions`, `honeyguide-context`, `honeyguide-routing` and `honeyguide-evals`.
The wheels are attached to this release too.

Honeyguide needs Python 3.11 or newer. It is tested on Linux, on Python 3.11 and 3.13, on
SQLite and on Postgres 16 with pgvector.
