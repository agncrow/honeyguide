# Changelog

All notable changes to Honeyguide are recorded here. The project follows
[semantic versioning](https://semver.org/); before 1.0, minor versions may change public
interfaces.

## 0.3.0 - 2026-12-20

Plain Python where it fits, and more control over what models see and what agents write:
nodes and steps as plain functions, project templates, answer checks, hooks around model
calls with redaction of personal data, deletes and actions that write several records, a
hash chain over the action ledger, workflows as tools of the MCP proxy, and evals on live
traffic. Run `honeyguide db migrate` after upgrading: it adds the ledger chain's tables,
the `writes` column of the action ledger and the table of live eval scores.

### Plain functions as nodes and steps

- A graph node may be a plain function. It runs in a worker thread and gets a
  `SyncContext`: the methods of the context (`step`, `model`, `tool`, `propose`, `sleep`,
  `wait_signal` and the rest) called without `await`. Each call is carried to the run's
  event loop and journaled as in an async node, so a plain node resumes after a crash in
  the same way. Plain nodes have a pool of 64 threads per process.
- `@step` takes a plain function, which runs in a worker thread like a plain tool. Call a
  step as `fetch(ctx, ...)` in a plain node and `await fetch(ctx, ...)` in an async one.
- A plain node that runs out of time cannot be stopped; its next call to the context
  raises `asyncio.CancelledError`, and nothing it does after the timeout is journaled.
- Test a plain node with `SyncContext(LocalContext(...))`.

### Projects from a template

- `honeyguide new PATH` makes a project in a new or empty folder: code, tests that pass
  and a README with the commands to run it, none of which needs a model or an API key.
  `--template agent` (the default) is an agent with a tool and a typed answer;
  `workflow` is a durable workflow of plain functions that waits for a person; `write`
  proposes a change to a simulated CRM that a person approves. Honeyguide's own suite
  runs each template's tests and code, so a template cannot fall behind a release.
- The `db` fixture of `honeyguide.core.testing` no longer puts a `postgres` mark on its
  Postgres case, so a project that imports the module without registering the mark
  gets no warning.

### Answer checks

- `Agent(checks=[...])` checks an answer beyond its shape. A check is a plain function
  of the answer, or an async function of the context, the state and the answer, for a
  check that needs the state or asks a model as a judge (its calls are journaled like
  the agent's own). It returns `None` or `True` when the answer passes, and a sentence
  that says what is wrong, or `False`, when it does not.
- An answer that fails a check is sent back to the model with that sentence, up to
  `check_retries` times (2). After that the run stops, or with
  `on_check_failure="escalate"` waits for a person, with the reason. Every failure is
  in the trace as an `agent.check_failed` event.

### Hooks around model calls

- `Runtime(model_hooks=[...])` runs code around every model call of every run: a
  `ModelHook` sees the request before it is sent and the answer before the node gets it,
  and can change both. Hooks run in order before the call and in reverse after it, and a
  hook that raises stops the call before anything is sent. The journal holds the request
  as the hooks left it and the answer as the model gave it, and a custom event
  `model.hooks` names each hook that changed something, with what it noted. A model call
  that a hook makes is journaled like any other and does not go through the hooks.
  `LocalContext(model_hooks=[...])` runs them in tests.
- `RedactPII()` replaces e-mail addresses, phone numbers and US social security numbers
  in the messages with placeholders such as `[EMAIL_1]` before the model sees them, and
  puts the values back into the answer, its tool calls and its structured output. Pass
  `patterns=` for other kinds of data, and `restore=False` to keep the placeholders.

### Deletes, and actions that write several records

- `Write.delete(record_id)` deletes a record. The preview reads the record and lists
  every field that will be gone, the approval is bound to that version of the record, a
  delete of a record that is already gone ends as `noop`, and after a lost answer the
  plane reads the record: gone means deleted. A delete cannot be compensated. The
  connector must be a `DeleteConnector`; `SimulatedCrm` and `SalesforceConnector` are.
  Salesforce takes no condition on a delete, so its connector compares the record's
  last modified date just before it deletes.
- `default_policy()` asks a person to approve every delete (rule `delete`).
- `Write.several(...)` writes several records of one system as one action, for jobs such
  as merging duplicates. Policy decides on all the writes together and one approval
  covers them all. The writes are made in order, each with its own idempotency key (the
  action id, a colon and the write's number), and each is recorded before the next is
  sent: after a crash the plane finds out about the one write that may have been in
  flight and goes on from there. A write that already holds its values is skipped. A
  write that is refused leaves the earlier ones in place, and the action ends saying
  which; `compensate()` undoes those updates, last first. One action writes at most
  `MAX_WRITES` (50) records.
- `Write.update`, `Write.create` and `Write.delete` take `object_type=` for a write to
  another object type of the same system, and `Write.call` takes `operation=`. A field of
  another object type is put on an action's allowlist as `"Type.Field"`.
- `ActionDiff` has `parts` and the operations `delete` and `several`; `WriteReceipt` has
  `parts`. The hash of a diff for one record is unchanged. `PolicyInput.operations()`
  and `writes()`, and `operations`, `writes` in the input that OPA and Cedar see, tell a
  policy what an action does. Invariants see each record in `Check.records`.
- The blast-radius caps count each record an action writes. The ledger has a new
  `writes` column (migration `actions:5`).
- Slack and the approvals page show a delete with the values that will be gone, and
  several writes as a numbered list.

### A ledger that shows changes made afterwards

- With `HONEYGUIDE_LEDGER_KEY` in every process that writes actions, each stage entry of
  the action ledger is linked into its tenant's hash chain (HMAC-SHA256 with that key) in
  the same transaction. `HONEYGUIDE_LEDGER_CHAIN=on` makes a chain without a key, and
  `ActionPlane(ledger_chain=LedgerChain(...))` sets it from code. The chain is off until
  one of them turns it on.
- `honeyguide ledger verify`, and `Ledger.verify()`, finds a stage entry or a link that
  was changed, removed other than by a prune, or added by hand or by a process without
  the chain, and exits with 1. `honeyguide ledger head` prints where each chain ends:
  kept outside the database, those heads let `verify --heads FILE` find a chain that was
  rebuilt or cut short since.
- A prune adds a link that names the actions it removed. A process without the chain
  refuses to prune a tenant that has one, and a process with another key cannot add to
  a chain, so its writes fail.
- Run `honeyguide db migrate`: it adds the chain's two tables. In a benchmark on a local
  Postgres the chain added about 0.35 ms per stage entry, or 3 ms to a write of nine
  entries.

### Workflows as tools of the MCP proxy

- `MCPProxy(app=build_app, workflows=[...])` offers workflows of your application to MCP
  clients as tools, beside the tools of MCP servers or on their own. A call starts a
  durable run for the caller and answers with the run's result when it ends within
  `wait` seconds; otherwise with its run id, and the new `honeyguide_run_status` tool
  tells the client later how it ended. The same call within `repeat_window` is the same
  run, unless that run failed, stopped or was cancelled.
- `WorkflowTool(workflow, name=, description=, fields=, version=)` names the tool and
  the state fields a client may give, so that a client's model does not fill in fields
  the workflow sets itself.
- The proxy executes the runs in its own process; `worker=False` leaves them to workers
  of your own. `honeyguide mcp-proxy` serves such a proxy as it serves any other.
- `Runtime.find(idempotency_key)` returns the run that was started with a key.

### Evals on live traffic

- `LiveEvals(name, checks=[...], sample=0.1)` scores a sample of the runs that end in
  production with the checks of an eval suite. It is a target of a `WebhookDispatcher`,
  which hands it each run that ends, from every worker. Which runs are in the sample
  depends on the run id alone. `workflows=`, `statuses=`, `tenants=` and
  `exclude_tenants=` narrow it down, runs tagged `no-eval` are never scored, and
  `max_per_hour=` caps what judges cost.
- Checks see a run through `redact`, `Redactor.with_pii()` by default, so a judge's model
  never sees e-mail addresses, phone numbers, US social security numbers or credentials,
  and checks do not get the trace. Only the scores are kept, in the new table
  `hg_eval_live_scores` (migration `evals:2`).
- `live_summary(db, since=...)` and `honeyguide eval live` show the pass rate of each
  workflow version with its confidence interval, each check, and the runs that failed.
- A check that cannot give a verdict, such as a judge whose model does not answer, is
  tried twice more before it counts as failed.
- `live.score_run(db, run_id)` scores one run now, for runs that ended before the
  dispatcher started.

### Documentation

- New sections in the guides for each feature above, and two new examples checked by the
  test suite: `examples/write-back/merge_duplicates.py` (a delete with approval, a merge
  of duplicate leads in one action, and a merge stopped halfway and compensated) and
  `examples/mcp/workflow_tools.py` (a workflow offered to MCP clients as a tool).

### Fixes

- Retrying a failed run made again the call with the highest number in the failed step.
  When a node ran calls side by side and one failed after a call with a higher number had
  finished, the retry failed again at once. A retry now makes again the call that failed
  last.

## 0.2.0 - 2026-12-20

Honeyguide in front of other programs: MCP clients, HTTP callers, Slack, webhooks and
OpenTelemetry collectors, with every write still going through the action plane. Run
`honeyguide db migrate` after upgrading: it adds the tables and indexes below.

### MCP: tools for agents, and a governed proxy for any client

- `MCPServer` (`honeyguide.actions.mcp`, extra `mcp`) connects to an MCP server over
  stdio, streamable HTTP or a transport you give, and sorts its tools into reads and
  writes from their annotations, with `reads`, `writes`, `exclude` and `risk` to correct
  them. A tool without annotations is a write. A dropped connection is opened again in
  the background.
- An agent gets the read tools as its tools, journaled and labelled with the server's
  trust (`external` by default), and the write tools as actions named `<server>.<tool>`.
- A new write operation, the *call*: `Write.call(arguments)`, the `CallConnector`
  protocol, and `WriteReceipt.output` with what the target answered. The plane governs a
  call like any write but cannot read it back, so a call whose outcome is unknown ends as
  `needs_human`. [RFC 0001](https://agncrow.github.io/honeyguide/rfcs/0001-action-contract/)
  describes it.
- `MCPProxy` (`honeyguide.server.mcp_proxy`) serves the tools of MCP servers to any MCP
  client, such as Claude Desktop, Claude Code or Cursor, as `<server>__<tool>`. Reads
  pass through. A write is decided by policy, waits for a person when policy asks, and is
  sent once: the same call from the same caller within `repeat_window` (10 minutes) is the
  same action. What a caller read in the last `remember_reads` seconds counts in the
  provenance of their next calls. A call that waits answers with its action id, and the
  `honeyguide_action_status` tool tells how it ended.
- `honeyguide mcp-proxy --proxy module:attribute` serves it over stdio, or over streamable
  HTTP with `--http`, where every request needs an API key.
- The action plane's housekeeping leaves alone the actions its registry does not declare,
  so an application and an MCP proxy can share a database. Before, a plane continued
  every action in its database and set another application's approved actions aside as
  invalid.

### An HTTP API for runs and approvals

- `api_app(runtime, plane=..., api_keys=[...])` (`honeyguide.server`) is an ASGI service
  with no new dependency. Routes under `/v1` start, list, show, signal, cancel and retry
  runs, publish events, give a run's journal as JSON or as server-sent events that resume
  with `Last-Event-ID`, give its trace, and list, show and decide approval requests, with
  `diff_hash` to make sure the change decided is the one shown.
- `ApiKey` binds a key to a tenant and a principal; a front end's key (`acts_for_users`)
  may name the signed-in person in `Honeyguide-User` and `Honeyguide-Roles`. Browser
  requests from other sites are refused.
- `WebhookDispatcher` tells other systems when a run ends and when an approval is asked
  for, decided, expired or voided. It reads the database, so it sees every worker; it
  records each delivery before sending it, signs it with HMAC-SHA256 over a timestamp and
  the body (`verify_signature` checks it), and retries for about a day. Any number of
  dispatchers can share a database, each keeping its own place per target.
- `honeyguide serve` runs the service with uvicorn (extra `server`), with the key in
  `HONEYGUIDE_API_KEY`, a worker in the same process with `--worker`, and the
  application's `api_keys`, `webhooks`, `slack` and `targets` attributes.

### Approvals in Slack and on a page

- `SlackApprovals` posts each approval request to a channel, with the exact change, why a
  person must decide, the agent's reason marked as not checked, and Approve and Reject
  buttons. Presses are checked with the app's signing secret and decided as the person
  `people` or `resolve` names, under the usual rules. The message changes when the
  request is decided anywhere, expires or is voided.
- `GET /inbox` serves a page where people decide what waits for them, signed in with a key
  of their own or through a sign-in proxy. It sends a strict content security policy and
  shows request contents as text only. `approvals_page=False` turns it off.
- The approval inbox leaves out requests the caller has already decided on.

### Keeping data only as long as needed

- `Runtime.prune`, `ActionPlane.prune` and `WebhookDispatcher.prune` delete runs, actions
  and delivery records that ended before a time you give, in batches. A run that has not
  ended is never deleted, nor is a run tagged `legal_hold` (`HOLD_TAG`), or the actions of
  such a run, or an action that still needs a person.
- `honeyguide prune --older-than 180d [--actions-older-than 730d]` shows what it would
  delete and asks, or deletes with `--yes`; `--dry-run`, `--tenant`, `--workflow` and
  `--keep-tag` narrow it. On Postgres the journal's append-only triggers let a delete
  through only inside a transaction that opts in.

### Traces to OpenTelemetry

- `OtlpExporter` sends the trace of every run that ends over OTLP with HTTP and JSON. It
  reads the standard `OTEL_EXPORTER_OTLP_*`, `OTEL_SERVICE_NAME`,
  `OTEL_RESOURCE_ATTRIBUTES` and `OTEL_SDK_DISABLED` variables, and `honeyguide worker` and
  `honeyguide serve` use it when an endpoint is set. A collector that is down gets the
  traces later; one that refuses a trace is not asked again.

### Model providers

- `AnthropicProvider(platform="bedrock" | "bedrock-runtime" | "vertex", region=...,
  project_id=...)` reaches Claude in Amazon Bedrock (the Messages API, or InvokeModel) and
  on Vertex AI, with the platform's credentials. New extras `bedrock` and `vertex`. Where a
  platform lacks server-side fallbacks, `inference_geo` or the Models API, the adapter says
  so instead of sending a request that cannot work.
- Gemini through its OpenAI-compatible endpoint: `GEMINI_BASE_URL`, a `reasoning_effort`
  model option, and the reasoning signatures Gemini attaches to tool calls kept and sent
  back to the same model, without which Gemini 3 and later refuse the next turn.
- Live tests in `tests/live` call the Claude API, OpenAI, Gemini, Claude in Amazon Bedrock
  and a Salesforce sandbox. They run only with `HONEYGUIDE_LIVE_TESTS=1` and the
  service's keys, and every night in the Live APIs workflow with the repository's
  secrets.

### Salesforce

- `SalesforceClientCredentials` gets access tokens with the OAuth 2.0 client credentials
  flow, for one org (`SalesforceOrg`, or `SalesforceOrg.from_environment()` from
  `SALESFORCE_DOMAIN`, `SALESFORCE_CLIENT_ID` and `SALESFORCE_CLIENT_SECRET`) or one org
  per tenant. A token is kept until the org refuses it.
- A write that cannot get a credential, or whose org answers from an address that is not
  https, now fails with the reason. Before, it ended with an unknown outcome, although
  nothing had been sent.

### Documentation

- New guides: [MCP servers and clients](https://agncrow.github.io/honeyguide/guides/mcp/),
  [HTTP API and approvals](https://agncrow.github.io/honeyguide/guides/server/), and a
  [security and compliance mapping](https://agncrow.github.io/honeyguide/architecture/compliance/)
  to the OWASP Top 10 for Agentic Applications and the EU AI Act. New examples in
  `examples/mcp` and `examples/server`, checked by the test suite like the others.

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
