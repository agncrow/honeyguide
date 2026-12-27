# Changelog

All notable changes to Honeyguide are recorded here. The project follows
[semantic versioning](https://semver.org/); before 1.0, minor versions may change public
interfaces.

## Unreleased

- Projects made by `honeyguide new` keep `.env` files, where keys often are, out of git.
- The live tests also run a LangChain agent with Claude, whose payment tool is behind
  `SafeActions`: a refund waits for a person, pauses the graph, is made once, and is not made
  after a rejection. They need `ANTHROPIC_API_KEY`, and the payment tool only writes into a
  list. The adapter for Claude and the LangChain drop-in have passed them with Claude Opus
  5.5, and run them every night.

## 0.4.1 - 2026-12-27

Fixes for the safe tools that came with 0.4.0, `SafeActions` and the drop-in for LangChain and
LangGraph. They come from reading that code again line by line, and from using it as an
application does: slow calls and many at once, tools that share a name, answers that get lost,
processes that crash, fork or exit in the middle of a call, odd arguments and answers, tools
loaded from an MCP server, and LangGraph's development server. Each fix has a test that fails
without it.

**Upgrade if you use `SafeActions`.** In the cases of the list "Calls made twice, or by the
wrong tool", 0.4.0 could make a call twice, or make it with another user's tool.

Run `honeyguide db migrate` after upgrading. On Postgres it adds an index that finds earlier
requests in a large ledger. Everything works without it, only slower as the ledger grows.

### Before you upgrade

- **Some tools are refused now when they are wrapped**: a second, different tool with the same
  name, and tools that take LangChain's `RunnableConfig`, that answer with a LangGraph
  `Command`, that call `interrupt()` themselves or that have an argument named `config`. The
  error says what to do instead, and the guide "Use with LangGraph and LangChain" lists them.
- **`SafeActions` gives up on no call**, unless its settings name a `write_timeout`. It gave up
  after 20 seconds. Give the clients in your tools timeouts of their own.
- **A `ToolException` raised over another error**, such as a timeout, leaves open whether the
  call was made. Raise it `from None` when your API says for certain that nothing was done.
- **Arguments that a call leaves out count with their defaults.** A call that 0.4.0 recorded
  without them is not recognised when it is asked for again.

### Calls made twice, or by the wrong tool

- Two different functions or tools with the same name replaced each other without a word. A
  person approved a call of one, and the other made it. With tools that are built anew for each
  user, that was another user's tool.
- A tool that takes LangChain's `config` got the config of whoever had called first, when the
  housekeeping made its call after an approval.
- An error that came after the work was done counted as "not made", and asking again made the
  call a second time: a pydantic `ValidationError` in the function's own code, and a
  `ToolException` raised over another error. The outcome of such a call is unknown now. It is
  looked up or sent again with its key, and otherwise a person finds out.
- A function with a `lookup` that took longer than 20 seconds was called twice: the lookup could
  not see the call that was still being made. A process now holds a call for as long as it
  takes.
- A call with a `key_argument` whose answers were all lost ended as failed, and asking again sent
  it with another key. A person finds out now.
- Outside a conversation, asking again after `repeat_window` seconds while the first request
  still waited for a person made a second one, and approving both made the call twice. A request
  is the same one for as long as it waits, and for `repeat_window` seconds after it ended.
- A call recorded in shadow mode answered the same live call for good. And a call that waited
  for a person when shadow mode was turned on was made all the same once it was approved.

### Calls that hung, were cut off or ended as unknown

- Functions and tools run where they would run without Honeyguide: a plain one in the thread that
  calls it, an async one on the event loop that awaits it. A SQLite connection, or an HTTP
  client or a lock of the application's event loop, works in them, also after `safe.approve`. A
  call that nobody waits for has a thread of its own, so a slow one holds up no other.
- Safe functions that call safe functions no longer wait for each other for ever when many do so
  at once.
- `safe.close()` and the end of the program let the calls that are being made end, so that what
  they did is recorded.
- A process that is forked after the first call, as `multiprocessing` can do, starts over. Its
  next call hung.
- `sys.exit()` in a function, or Ctrl-C, stops the caller and not the event loop of the ledger,
  which left every later call hanging.
- A tool's artifact that has no JSON form, such as an object, is kept as its text, and so is an
  answer that contains itself. The call was made, and it ended as unknown.
- A plain function that returns a coroutine, such as a lambda around an async function, is
  awaited.
- What a function raised is logged, and it stands in the reasons of the action, for the person
  who has to find out what happened.

### What is asked for, and what comes back

- A second call with the same `key=` and other arguments says that the request was made before,
  how the arguments differ and what became of the first call. A function's call comes back as
  `invalid`, and a model gets an error message. It used to say that an action id "was already used
  for a different proposal". When the first call was not made, the second is a new request; it was
  refused for good.
- The tool's own model reads the arguments before a person is asked, and its word counts. The
  text `"10"` is taken for a number, as it is without Honeyguide, and what a validator of the
  model refuses is refused at once and not after the approval.
- A person approves the whole call: arguments that were left out appear with their defaults.
- Functions that take one pydantic model, methods of an object, and LangChain's `Tool` with one
  text as its input can be wrapped. A class, a generator, or a function that takes its
  arguments by position only is refused when it is wrapped, and not with its first call.
- A call that is being made for somebody who asked before answers "Not finished yet: this call is
  being made right now". It answered that the call is tried again later. A call that may have
  been made, while that is being found out, answers "Not known yet".
- When a person has found out what became of a call, asking again says so.
- Mistakes in the set-up, such as a database without Honeyguide's tables, raise a
  `ConfigurationError` in the application. The model was told about them. `interrupt=True` where
  there is no graph to pause says so; it raised a `KeyError`.
- `safe.pending()` returns every request that waits. It stopped at 100.

### New

- `safe.start()` opens the ledger and starts the housekeeping when your application starts, so
  that calls that were approved while it was down are made without waiting for the next call.
- `aapprove`, `areject`, `apending`, `atick`, `arun` and `aclose` for async code. The methods
  without the `a` hold up its event loop.
- `PlaneSettings(write_timeout=None)` lets a write take as long as it takes. The worker that
  makes it renews its claim meanwhile.

### The action plane

- An action whose answers were all lost ends as `needs_human`, also when its attempts run out or
  a kill switch stops it. It ended as `failed` or `blocked`, which say that nothing was written.
  From the second lost answer on, the attempts are as far apart as after any other transient
  error.
- Shadow mode is looked at again right before a write.
- An action whose outcome is unknown says in its reasons what the target or the connector
  answered last, and one that somebody else is writing says so.

## 0.4.0 - 2026-12-26

Safe tools for the agent you have: `SafeActions` puts plain functions and LangChain tools
behind the action plane, so an agent on LangGraph, LangChain or no framework at all gets
policy, approval of the exact call, calls made once and the ledger. And fixes from a review
of the whole code base, package by package, and from testing it harder than before: worker
processes killed, frozen and cut off from the database at random moments, the HTTP service
stopped the way systemd and Docker stop it, hundreds of thousands of odd requests, and the
test suite run with the oldest supported versions of every dependency and on Python 3.14.
Each fix has a test that fails without it.

Run `honeyguide db migrate` after upgrading. On Postgres it adds a column to the memory
tables. `await memory.reindex(scope=scope)`, once for each tenant, then makes the email
addresses, URLs and invoice numbers in the items that are there already findable.

### Safe tools for the agent you have

- `SafeActions` puts plain functions and the tools of other agent frameworks behind the
  action plane, without moving the agent onto Honeyguide's runtime. `@safe.tool` on a
  function, sync or async, makes each call an action whose input is the function's
  arguments: policy decides, a person approves the exact call when policy asks for it, the
  call is made once, and the ledger records it. With no database named, the ledger is the
  SQLite file `honeyguide.db`, as for `Runtime.open()`.
- `safe.tool(langchain_tool)` returns a LangChain tool with the same name, description and
  arguments, for LangChain's `create_agent` and for LangGraph. A call that was made answers
  with what the tool answered. A call that waits for a person answers so, or, with
  `interrupt=True`, pauses the graph until a person has decided. `pip install
  "honeyguide[langchain]"` installs what it needs.
- The same call is one action: in a LangGraph thread for as long as the thread lasts, and
  otherwise within `repeat_window` seconds; `key=` names the request instead. The same tool
  call, run again by LangGraph after an interrupt or a crash, gets its first answer back. A
  call that a person rejected stays rejected, and one that was not made for another reason
  is asked anew.
- `key_argument` gives a tool the action's idempotency key to pass on to an API, and
  `lookup` asks your system whether a call was made, so that a call a crash left in flight
  is settled instead of being sent again. Without either, it goes to a person.
- `safe.approve`, `safe.reject`, `safe.pending` and the `honeyguide approvals` commands
  decide the requests. A housekeeping task makes approved calls, retries and settles calls
  left in flight, every 5 seconds by default.
- `ActionPlane.propose` takes `node` and `visit`, which the ledger keeps as where a proposal
  came from, and `ActionResult.output` is what a call answered.
- A new guide, "Use with LangGraph and LangChain", and two examples:
  `examples/langgraph/refund_agent.py` pauses an agent for a person's approval, and
  `examples/langgraph/kill_and_resume.py` kills an agent in the middle of a refund and
  resumes it from LangGraph's checkpoint, with the tool as most tools are written (two
  refunds) and behind Honeyguide (one). The README starts with the problem Honeyguide
  solves, the crash demo, and a tool put behind Honeyguide.

### Before you upgrade

- **Cedar policies need cedarpy 4.8.5.** With the older versions that were allowed before,
  every request was denied.
- **In tests, `LocalContext` raises what a run raises.** A step or a tool that fails gives
  `CallFailedError`, with the original error in `error_type`, and results pass through JSON.
- **A memory key belongs to one account.** A write for one account used to replace what
  another account, or the whole tenant, had under the same key. `MemoryStore.outdated_chunks`
  replaces `chunks_to_embed`.
- **The evaluation gate refuses a result in which nothing was tested**, and tags that no case
  has are an error. A misspelt `--tag` used to pass the gate.
- **Options that name something cannot be empty.** `kill-switch release --tenant "$TENANT"`
  with a variable that was not set released the switch for every tenant.
- **An action writes a record once.** Two writes to one record in a `Write.several` are
  refused. The second one always ended in a conflict.
- **`max_api_usage` no longer stops the Salesforce connector for good.** One request goes out
  every `retry_after` seconds once the share is used.
- **A stream that ends without a finish reason fails.** The tool calls of an answer that was
  cut off are not passed on, and a refusal has the finish reason `content_filter`.
- **A run fails once it has taken five workers in a row down with it**, with nothing of it
  finished in between. It used to be started again without end. `max_run_restarts` in
  `RuntimeSettings` changes the number.
- **Idle transactions end after five minutes** on Postgres (`idle_transaction_timeout=`).
- **A conditional edge from `START` is refused.** It was never followed.
- **A cron day field that starts with `*`**, such as `*/2`, narrows the other day field, as in
  cron itself. It used to widen it.
- **`Annotated[..., Field(description=...)]` on a tool's argument reaches the model.** A graph
  with such a tool therefore counts as changed code when you deploy this release.
- The HTTP API refuses `NaN` and `Infinity` in a body, and keys of more than 1,000 bytes.

### Durable execution

- A run could stay `running` for ever. When the connection to the database broke before the
  answer to a claim arrived, or while a run was handed back, the worker went on renewing a
  lease on a run that it was not executing. In a test that cut connections at random, a fifth
  of the runs hung.
- A node whose own code kills its worker, or blocks the event loop for longer than a lease,
  no longer takes one worker after the other down for ever. After five in a row the run fails
  with a `WorkerCrashLoop` error, as a call has done before. From the second time on it waits
  before each new try, and workers keep such runs apart, so that the runs beside it finish.
- A database that is away for a moment no longer fails the run, and node code cannot go on
  down its error path after it. The run is handed back and goes on from its journal.
- On Postgres, a worker whose machine or network went away could leave rows locked, which
  kept its runs from other workers until Postgres noticed, two hours by default.
- A worker that was told to stop ended its heartbeat first. With a `--grace` longer than a
  lease another worker took over runs that were still at work, and their calls were made
  twice. A worker also no longer claims a run that it is executing itself, after an outage
  longer than a lease.
- A cancel request that arrived as the run paused was lost, and a run whose worker had died
  could not be cancelled before another worker took it. Both are carried out now.
- A router, a reducer or a merged state that raises fails the run. The run went back to the
  queue and raised again, without end. The same goes for a cancellation that nobody asked for.
- Taking a signal and another write of the run could wait for each other for ever.
- Two waits never get the same signal, a signal delivered twice at once is stored once, and
  work that is discarded gives its signals back.
- Retries that wait longer than a couple of seconds no longer count as crashes of the worker,
  and a step with `idempotent=False` can wait for its retry.
- `retry()` repeats the calls that ended the node, not one whose failure the node had handled,
  and lets a step with `idempotent=False` run again once.
- `run()` could lose its new run to a worker on the same database, and `drive()` stopped
  renewing its lease after one failed heartbeat.
- Input given under an alias, and fields that a validator fills from it, carry their trust
  label. The timeout and the time budget of a subgraph node apply.
- Only the process that has the recording executes a run in the mode `replay`.
- Tenant limits that cannot work are refused. A weight of 0 stopped the queue on Postgres.
- Workers no longer warn that they lost the lease on runs that have just ended.

### Schedules and events

- Registering a schedule again, as an application does each time it starts, keeps its next
  time. With frequent restarts an hourly job never ran.
- A fire time is not lost when a worker stops in the middle, one schedule that cannot start
  does not hold up the others, and a schedule of another tenant is not replaced.
- `every=` counts from the time the schedule was due, so the times no longer drift.
- A workflow that subscribes to an event twice gets a run for each subscription that matches.
- A version registered with `default=True` stays the default, whatever is registered later.

### Safe actions

- A Salesforce write counts as made when only the read of the record's new version fails. The
  write used to be sent again, which could make a second record, or be reported as refused.
- An action that writes several records and meets a change halfway keeps the writes it has
  made. The approver is told which they are and decides on the rest. However such an action
  ends, its reasons say what it wrote, the writes count against the caps, and what someone
  else deleted meanwhile does not keep it from being compensated.
- Housekeeping goes on with proposals whose record could not be read, gives up on an action
  that only raises errors, and gets past the 200 oldest actions and past a target that does
  not answer.
- The approval inbox finds requests behind any number of requests for other people, and
  deciding a batch covers all of it. It could show nothing.
- `approval_binding="fields"` asks again when policy wants more or other approvers.
- `ledger verify` no longer reports an entry that was written while the chain was started.
- Deciding on an approval logs a warning when `plane.connect(runtime)` was forgotten: the
  paused run was not woken, and nothing said why.

### The HTTP service, webhooks and Slack

- `honeyguide serve` did not stop on SIGTERM or Ctrl-C while a client was following a run that
  waits. With `--worker`, it dropped the runs at work, which then waited for their leases to
  run out. It now ends the streams, hands the runs back and exits with 0; `mcp-proxy --http`
  does the same. In your own server, call `ApiApp.end_streams()`.
- `serve --worker` ends, and says why, when its worker cannot start. It went on without one.
- Approval events were never sent when the service started before the action tables existed.
  An error between finding an event and recording it lost the event.
- Two services could send the same event, or send one again before its time. 100 deliveries
  of a webhook that was removed held up all others, and so did a receiver that was down. Each
  target is served on its own now, in the order things happened.
- Slack refused a request whose summary was longer than 3,000 characters, so nobody was
  asked. Messages have a bounded size and say when they do not show all of a change. A
  decision goes on when Slack is down, and a press that fails is answered.
- Bodies nested too deeply, priorities beyond 32 bits, odd headers and keys with half a
  character are refused or ignored. They answered 500.
- `honeyguide.server` carries its types, so type checkers see them.

### Memory and retrieval

- The injection detector could block the event loop: 2 KB of hostile text took 7 seconds, and
  twice as much eight times as long. The time now grows with the length of the text.
- On Postgres the keyword search never found email addresses, hosts, paths, versions or
  invoice numbers. It now finds all of one, or a part.
- Text with a NUL or half of a surrogate pair is stored with a replacement character.
- Two writes at the same time cannot both have one episodic key, and a review sees what
  another review, a write or a deletion did meanwhile.
- A playbook that starts with a byte order mark lost its header, and with it the list of
  tenants that may read it. Quoted values in lists work.

### Model routing

- Streaming from an OpenAI-compatible server lost text that held certain line separators, and
  counted an answer that broke off as whole.
- Parallel tool calls that share an index, as Gemini streams them, were merged into one.
- A refusal that comes in its own field is a refusal, not an empty answer.
- A caller that hangs up stops the call at the gateway service. The model went on writing an
  answer that was paid for and that nobody read.
- The semantic cache no longer fails a call when another empties the group meanwhile, and the
  spend ledger in memory drops what is older than 31 days (`keep_seconds=`).

### Agents, tools and state

- A model's answer or a web page with a NUL or half of a surrogate pair stopped the run on
  Postgres. Such characters are replaced with U+FFFD.
- State models with aliases or computed fields, and results of such models, are read back.
- Two tools of an agent with the same name are refused, also when one is an action, and the
  text in a data block cannot close the block.
- `RedactPII` leaves its own placeholders alone. The e-mail pattern took time that grew with
  the square of the text.
- `Trace.redacted()` also masks errors, pins, tags, the idempotency key and the principal's
  attributes.

### Evaluation and the command line

- `no_leak` finds a secret with quotes, line breaks or non-ASCII letters in JSON, and looks at
  error messages. `no_write` and `writes_only` count an action that made some of its writes.
- A baseline without verdicts is no measure, `alpha=1.0` compares the pass rates as they are,
  and `max_cost_increase` compares the cases that are in both results.
- A mistake in a suite stops the attempts under way, a clean-up that fails does not end the
  others, and `add_trace` does not overwrite the recording of another suite.
- Suite files and `--input` files are read in UTF-16 and with a byte order mark.
- `approvals show` lists what a delete removes.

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
