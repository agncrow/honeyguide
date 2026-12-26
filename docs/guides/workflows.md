# Durable workflows

A workflow in Honeyguide is a graph of nodes over one typed state. The runtime executes
it and writes everything that happens to a journal in the database. Because of that
journal a run can survive the death of its worker, wait for days without holding a
process, and be inspected and replayed afterwards.

This guide covers the whole workflow API. If you have not run a workflow yet, start with
[Getting started](../getting-started/index.md).

## State

The state is a pydantic model. A node receives the current state and returns only the
fields it wants to change.

```python
from typing import Annotated

from pydantic import BaseModel

from honeyguide.core import append


class LeadState(BaseModel):
    lead_id: str
    score: int | None = None
    notes: Annotated[list[str], append] = []
```

When several nodes run in parallel, their updates are merged field by field. A field
needs a *reducer* if more than one of them may write it. Declare one with `Annotated`:

| Reducer | What it does |
|---|---|
| `append` | Adds the new items to the end of a list. |
| `union` | Like `append`, without duplicates. |
| `add` | Adds numbers. |
| `merge_dict` | Merges a dict into the current one. Later keys win. |
| `keep_last` | Keeps the last value written. |

If two parallel nodes write the same field and it has no reducer, the merge is ambiguous.
The run fails with `ConcurrentUpdateError` instead of picking a winner at random.

The input of a run is validated against the state model, so an unknown field or a wrong
type is rejected when the run is started.

## Nodes

A node is a function that takes the context and the state, usually an `async def`:

```python
from typing import Any

from honeyguide.core import Context


async def score(ctx: Context, state: LeadState) -> dict[str, Any]:
    return {"score": 80, "notes": ["scored"]}
```

What a node returns decides what happens next:

| Return value | Effect |
|---|---|
| a dict or a pydantic model | Update the state and follow the node's edges. |
| `None` | Change nothing and follow the edges. |
| `Command(update=..., goto=...)` | Update the state and choose the next node. |
| `Stop(reason=...)` | End the run in the `stopped` state. |
| `Escalate(reason=..., to=...)` | End the run in the `escalated` state, for a person to take over. |

An agent is also a node. See [Agents and tools](agents.md).

### Plain functions

A node may be a plain function. It runs in a worker thread, so blocking code in it holds
up nothing else, and it gets a `SyncContext`: the methods of the context, called without
`await`. A step may be a plain function too:

```python
from honeyguide.core import SyncContext, step


@step
def fetch_rate(currency: str) -> float:
    return RATES[currency]  # a blocking call, such as requests.get(...)


def price(ctx: SyncContext, state: Quote) -> dict[str, Any]:
    rate = fetch_rate(ctx, state.currency)
    return {"total": state.amount * rate}
```

Each call is carried to the run's event loop and journaled as the same call in an async
node, so a plain node resumes after a crash in the same way. An async node calls a plain
step with `await fetch_rate(ctx, ...)`; a plain step runs in a worker thread there too.

A plain node makes its calls one after another; there is no `asyncio.gather`. Plain
nodes share a pool of 64 threads per process. A thread cannot be stopped, so a plain node
that runs out of time goes on until its next call to the context, which raises
`asyncio.CancelledError`; nothing it does after the time limit reaches the journal. To
test one, wrap a `LocalContext`: `price(SyncContext(LocalContext()), state)`, or in an
async test `await asyncio.to_thread(price, SyncContext(ctx), state)`.

## Edges and routing

```python
from honeyguide.core import END, START, Graph

graph = Graph("lead_assignment", LeadState)
graph.add_node("score", score)
graph.add_node("assign", assign)
graph.add_edge(START, "score")
graph.add_edge("score", "assign")
graph.add_edge("assign", END)
```

`graph.compile()` validates the graph: unknown nodes, unreachable nodes and missing entry
points are reported before anything runs. `runtime.register(graph)` compiles it for you.

### Parallel branches and joins

Several edges out of one node start the targets in the same step. An edge with a list of
sources is a join: the target runs once, after all of them have finished.

```python
graph.add_edge(START, "news")
graph.add_edge(START, "filings")
graph.add_edge(["news", "filings"], "summarise")
```

### Conditional edges

A router is a function of the state that returns a key. The mapping translates keys to
node names. A router follows a node, so a graph cannot begin with one: start with a node
that returns `None` and route from there.

```python
graph.add_conditional_edges(
    "review", lambda state: state.decision, {"approved": "pay", "rejected": "decline"}
)
```

### Routing from inside a node

A node can choose its successor by returning `Command(goto=...)`. Declare the possible
targets with `destinations` so that the graph can still be validated.

```python
from honeyguide.core import Command


async def triage(ctx: Context, state: LeadState) -> Command:
    target = "enterprise" if (state.score or 0) > 70 else "self_serve"
    return Command(update={"notes": [f"routed to {target}"]}, goto=target)


graph.add_node("triage", triage, destinations=["enterprise", "self_serve"])
```

### Fan-out over a list

`Send` starts one visit of a node per item, each with its own typed message. The number
of visits is decided at run time.

```python
--8<-- "examples/quickstart/parallel_branches.py:fanout"
```

The complete example is `examples/quickstart/parallel_branches.py`. Its output shows the
visits of each step:

```text
--8<-- "examples/quickstart/expected/parallel_branches.txt"
```

A visit id such as `1.0:region` reads as step 1, task 0, node `region`.

### Handoffs

The message a node receives through `Send` or `Command(goto=..., handoff=...)` is a
`Handoff`: a pydantic model with a schema version. A node declares the type it takes with
`accepts`, and a message of another type fails the sender instead of reaching the
receiver.

A handoff can never carry the tenant or the principal. The runtime injects both from the
request that started the run, and a `Handoff` class that declares such a field is
rejected when it is defined.

A handoff type can also be declared *constrained*: it then has no field that could hold
free text, and the receiver's data counts as not influenced by text the sender read. See
[constrained handoffs](agents.md#constrained-handoffs).

### Ready-made shapes

Three helpers build common graphs:

- `sequential(name, state, [a, b, c])` builds a pipeline.
- `add_parallel(graph, source, [a, b], join="c")` adds a fan-out and its join.
- `supervisor(name, state, supervisor=agent, workers={...})` builds a supervisor agent
  that hands work to specialists and gets control back after each of them.

### Subgraphs

A graph can be a node of another graph. The child runs as nested visits of the same run,
so it is journaled and resumed like everything else.

```python
outer.add_node("team", inner_graph)
```

By default the child receives the parent's fields that have the same name in its own
state model, and the fields it changed are copied back. Pass `input=` and `output=` to
`add_node` to map between two different state models yourself.

### Loops

A graph may contain cycles. Every graph has a bound, `max_supersteps` (200 by default),
and a run that reaches it ends in the `stopped` state instead of looping forever.

## Steps

A step is a named unit of work whose result is journaled. It is an `async def` or, as
in [plain functions](#plain-functions), a plain function that runs in a worker thread.

```python
from honeyguide.core import RetryPolicy, step


@step(retry=RetryPolicy(max_attempts=5), timeout=10)
async def fetch_enrichment(domain: str) -> dict[str, str]: ...


async def enrich(ctx: Context, state: LeadState) -> dict[str, Any]:
    data = await fetch_enrichment(ctx, "example.com")
    return {"notes": [data["industry"]]}
```

Call a step with the context as its first argument. Its arguments and its result go into
the journal, so they must be values that convert to JSON. Pydantic models do.

| Option | Meaning |
|---|---|
| `retry` | How transient failures are retried. The default is three attempts with backoff. |
| `timeout` | Seconds before an attempt is abandoned. |
| `idempotent` | Set to `False` for work that must not run twice. See below. |
| `trust` | The trust level of the data the step brings in, for provenance tracking. |
| `name`, `version` | The name and version recorded in the journal. |

Only transient failures are retried: `TransientError`, timeouts and connection errors. A
`PermanentError`, or any other exception, fails the step at once. A retry delay longer
than a couple of seconds pauses the run instead of holding a worker.

### What happens after a crash

When a worker dies, another worker claims the run and executes the interrupted node
again from its beginning. Every call the node already completed is answered from the
journal, so the node quickly reaches the point where the first worker stopped.

| When the worker died | What the next worker does |
|---|---|
| After a step's result was journaled | Does not run the step again. |
| While a step was in flight | Runs the step again. |
| While a step with `idempotent=False` was in flight | Does not run it. The run ends in the `escalated` state for an operator. |
| Between the end of a node and the commit of its step | Does not run the node again. |

A step therefore runs *at least* once. Make steps idempotent, and keep writes to systems
of record out of steps. A write to another system goes through
a [safe action](write-back.md), which finds out whether a write landed before it sends
it again.
`examples/quickstart/crash_and_resume.py` shows the first two rows with a real killed
process.

A call that kills its worker every time is not retried forever. After five restarts
(`RuntimeSettings.max_call_restarts`) the call is failed for good.

The same goes for a node whose own code kills its worker, by using up the memory for
example, or keeps the event loop busy for longer than a lease. Once five workers in a row
(`RuntimeSettings.max_run_restarts`) have stopped with a run, and nothing of it was
finished in between, the run fails with a `WorkerCrashLoop` error that names the node.
[`honeyguide runs retry`](commands.md#runs) gives it another five.

Nobody can tell which of the runs at work in a dead worker was to blame. So from the second
time on, such a run waits in the queue before it is tried again: about 15 seconds, then a
minute, then four minutes with the default lease. A worker tries these runs one at a time
at first, and more of them side by side as they get further. So the others seldom fail along
with the one to blame, and after a power failure all of them are soon back at work.

A database that is away for a moment is not a failure of the run. The worker stops
executing it, whatever the node's code does with the error, and the run goes on from its
journal once the database is back.

### The one rule: nodes must be deterministic

Because a node is executed again after a crash, its code must make the same calls in the
same order each time. Anything that can differ between two executions has to go through
the context, which records the first answer and gives it back afterwards:

| Instead of | Use |
|---|---|
| `time.time()` | `await ctx.now()` |
| `random.random()` | `ctx.random()` |
| `uuid.uuid4()` | `ctx.uuid()` |
| an HTTP call, a query, a file read | a step |

If the journal says the node called one thing and the code now calls another, the
runtime raises `NonDeterminismError` and names the call. It never guesses.

Dicts in the state and in the results of calls reach the node with their keys sorted,
the first time it runs and after a resume, because Postgres does not keep the order of
the keys in JSON. Code that builds a string from a dict, such as
`json.dumps(state.ticket)` in a model request, builds the same string each time.

### Calls side by side

A node may start several calls at once:

```python
profile, history = await asyncio.gather(
    ctx.step(fetch_profile, state.lead_id),
    ctx.step(fetch_history, state.lead_id),
)
```

Calls are numbered in the order in which they start, and the journal is read by those
numbers. That gives one rule: **what runs side by side must be single calls on `ctx`.**
A chain of calls, such as a function of your own that makes two calls one after the
other, starts its second call at a moment that depends on timing, so that call can get
another number when the node is executed again, after a wait or a crash. When it does,
the runtime notices that the call does not match the journal and fails the run with
`NonDeterminismError`. Chains that should run in parallel belong in nodes of their
own, as [parallel branches](#parallel-branches-and-joins) or a
[fan-out](#fan-out-over-a-list). Each of those is a visit with its own numbering.

When one of the calls has to wait, the run pauses: for a timer, a signal, an approval,
or a model that asks to be left alone for a minute. The calls beside it that are in
flight are finished and recorded first, so none of them is made again when the run
wakes. A call that had not begun is made then. Two waits side by side wake the run for
whichever comes first.

The same holds when one of the calls fails. The node fails once the calls beside it
are finished and recorded, and a [retry](#starting-and-steering-runs) of the run does
not make them again. A time limit on the node, `add_node("work", work, timeout=30)`,
covers this wait as well: a call that is still in flight when the time is up is
cancelled. So is a call that the node started and never waited for.

Use `asyncio.gather` for this, not `asyncio.TaskGroup`. A task group cancels the calls
that are still in flight when one of them has to wait, and a cancelled call is made
again when the run wakes.

## Timers and signals

```python
await ctx.sleep(86_400)  # one day

answer = await ctx.wait_signal("review", timeout=3 * 86_400)
if answer is None:
    ...  # nobody answered in time
```

A sleep or a wait of more than a couple of seconds *pauses* the run: its status becomes
`waiting`, the worker moves on to other runs, and a worker picks the run up again when
the timer is due or the signal arrives. The deadline is stored in the journal, so it does
not move when the run is resumed.

Deliver a signal with the run id:

```python
await runtime.signal(run_id, "review", {"approved": True}, dedupe_key="ticket-812")
```

A signal sent before the run starts waiting is kept and delivered when it does. With a
`dedupe_key`, sending the same signal twice has no further effect, which makes webhook
handlers safe to retry.

## Starting and steering runs

```python
record = await runtime.start(
    "lead_assignment",
    {"lead_id": "L-1"},
    scope=scope,
    idempotency_key="lead-L-1",
)
```

`start` validates the input, creates the run and puts it in the queue. A worker executes
it. The most useful options:

| Option | Meaning |
|---|---|
| `scope` | The tenant and the principal the run acts for. Required. |
| `idempotency_key` | A second `start` with the same key and tenant returns the run that exists. |
| `budget` | Limits for this run. See [Budgets](#budgets). |
| `priority` | Orders runs within a tenant. Higher runs first. |
| `start_at` | Do not start before this time (epoch seconds). |
| `tags` | Free-form labels stored on the run. |
| `version` | Start on a specific version of the workflow. |
| `input_trust` | Pass `"external"` when the input was written outside the tenant, such as a web form. |

`runtime.run(...)` takes the same arguments, starts the run and executes it in the
calling process. It is the convenient form for scripts and tests.

Other operations on a run:

| Call | What it does |
|---|---|
| `runtime.get(run_id, scope=scope)` | Loads the run. With a scope, a run of another tenant is reported as not found. |
| `runtime.list_runs(scope=scope, status=..., workflow=...)` | Lists a tenant's runs. |
| `runtime.wait(run_id, timeout=60)` | Waits until the run has ended. |
| `runtime.stream(run_id)` | Yields journal events as they are written. |
| `runtime.cancel(run_id)` | Cancels the run. A run that is executing stops at its next call. |
| `runtime.retry(run_id)` | Puts a failed, stopped or escalated run back in the queue. Completed calls are not repeated. |
| `runtime.drive(run_id)` | Executes the run in this process until it ends or has to wait. |

### Run states

| Status | Meaning |
|---|---|
| `queued` | Ready for a worker. |
| `running` | Leased by a worker. |
| `waiting` | Paused on a timer or a signal. No worker is held. |
| `completed` | Reached `END`. |
| `stopped` | Ended on purpose before the goal, for example by a budget or by `Stop`. |
| `escalated` | Handed to a person or an operator. |
| `failed` | A node raised an error that was not retried, or a router or a reducer raised one. |
| `cancelled` | Cancelled by a caller. |

## Workers

In production, runs are executed by workers: processes that claim runs from the queue.

```python
import asyncio
import signal

from honeyguide.runtime import Runtime

from myapp.workflows import build_graph


async def main() -> None:
    runtime = await Runtime.open("postgresql://honeyguide:secret@db/honeyguide")
    await runtime.migrate()
    runtime.register(build_graph())

    worker = runtime.worker(concurrency=8)
    asyncio.get_running_loop().add_signal_handler(signal.SIGTERM, worker.request_stop)
    await worker.run()
    await runtime.close()


asyncio.run(main())
```

Any number of workers can share one database. Each worker holds a *lease* on every run it
executes and renews it with a heartbeat. If a worker dies, its leases expire (after 30
seconds by default) and other workers take the runs over. A worker that has lost its
lease can no longer write to the run, so a worker that was only slow cannot corrupt a run
that someone else has taken over. Its code may still be running for a while, so a call
can be made twice; [Ownership, commits and execution](../architecture/guarantees.md#ownership-commits-and-execution)
says what that means.

On shutdown a worker waits for its active runs, then hands back whatever is left. Those
runs resume on another worker.

Claiming is fair across tenants: one tenant with a large backlog does not starve the
others. `runtime.set_tenant_limits(tenant_id, max_concurrency=..., weight=...)` limits how
many runs of a tenant execute at once, or pauses a tenant.

## Budgets

Every run and every agent loop carries a budget. When a limit is reached the run ends in
the `stopped` state with the reason recorded. Nothing loops without a bound.

```python
from honeyguide.core import Budget

graph = Graph("lead_assignment", LeadState, budget=Budget(max_cost_usd=1.0, max_seconds=300))
```

| Limit | Default |
|---|---|
| `max_iterations` | 12 |
| `max_seconds` | 600 |
| `max_tokens` | 200,000 |
| `max_cost_usd` | 5.00 |
| `max_tool_calls` | 40 |
| `max_model_calls` | no limit |

A budget can be set on the graph, on one run (`start(budget=...)`) and as a default for
all runs (`RuntimeSettings.default_budget`). Time a run spends paused, waiting for a
timer or a signal, does not count against `max_seconds`.

!!! warning "A limit in money needs prices"
    `max_cost_usd` counts the cost the router computes from the prices in its catalog. A
    model without a price, such as one named by a string like
    `"anthropic:claude-opus-5-5"`, costs nothing as far as this limit can tell, and only
    the other limits apply. [Costs](real-models.md#costs) shows a catalog with prices.

## Triggers

A workflow can be started by an application event or on a schedule.

```python
runtime.on_event(
    "lead.created",
    "lead_assignment",
    input=lambda event: {"lead_id": event["id"]},
    when=lambda event: event.get("source") == "web_form",
)

await runtime.publish("lead.created", {"id": "L-1", "source": "web_form"}, scope=scope, dedupe_key="evt-551")
```

With a `dedupe_key`, publishing the same event twice starts each workflow once. Webhooks
are often delivered more than once, so pass the event id of the sender. A workflow that
subscribes to an event twice, with another `when=` for example, gets a run for each
subscription that matches.

```python
await runtime.schedule("nightly-refresh", "refresh", scope=scope, cron="0 2 * * *")
await runtime.schedule("poll", "refresh", scope=scope, every=900)
```

Cron expressions are evaluated in UTC. Workers fire schedules. When several workers run,
each fire time is taken by exactly one of them, and a schedule that was due several
times while no worker was running fires once. With `every`, the times are that many seconds
apart, however late a worker notices one of them.

An application can register its schedules each time it starts. A schedule that is there
already with the same timing keeps its next time, so frequent restarts do not put it off. The
name of a schedule belongs to one tenant, and another tenant cannot take it.

## Versions

A run is pinned to the version of the workflow it started with.

```python
graph = Graph("lead_assignment", LeadState, version="2")
```

New runs start on the highest registered version, or on the one registered with
`runtime.register(graph, default=True)`. A run that is in flight finishes on its own
version, so deploying new code never changes the path of a run that has already begun. Keep
the old version registered until its runs have drained:

```python
runtime.register(build_v1())
runtime.register(build_v2())
```

A worker that does not have a run's version gives the run back to the queue for a worker
that does.

To move a paused run to a new version on purpose, use `migrate_run`. It converts the
state and renames the node the run is waiting at:

```python
await runtime.migrate_run(
    run_id,
    "2",
    transform=lambda state: {"lead_id": state["lead"], "log": state["log"]},
    node_map={"wait": "hold"},
)
```

A node that is renamed runs again from its first call when the run wakes, because its
calls are filed under the node's name. Keep the name of a node in which a run waits for
an approval: under a new name the node proposes the change again as a new action, and a
person is asked a second time. The change is still written once. The first action is
never carried out, even if someone approves it: once the run has ended, housekeeping
cancels it.

If the code of a registered version changes without a new version number, the runtime
notices. `RuntimeSettings.on_code_change` decides whether that is a warning (the
default), an error, or allowed.

## Traces

Everything a run did is in its journal, and `runtime.trace(run_id)` returns it as a
`Trace`.

| Method | Returns |
|---|---|
| `trace.events` | Every journal event, in order. |
| `trace.node_path()` | The nodes the run visited. |
| `trace.trajectory()` | Every call as `node/kind:name`, in a canonical order. |
| `trace.calls()`, `trace.model_calls()`, `trace.tool_calls()` | The calls with their inputs, outputs and timings. |
| `trace.visits()` | One entry per node visit. |
| `trace.usage()` | Tokens, cost and call counts for the whole run. |
| `trace.final_state` | The state at the end. |
| `trace.first_divergence(other)` | The first call where two traces differ. Timings, costs and ids do not count as a difference. |
| `trace.fingerprint()` | A hash of the path and the results. Two runs that did the same have the same one. |
| `trace.to_json()`, `Trace.from_json(text)` | A portable copy of the trace. |
| `trace.spans()`, `trace.to_otlp()` | The run as OpenTelemetry spans. |
| `trace.redacted()` | A copy with secrets and personal data masked. |

A node can add its own events with `await ctx.emit("name", {...})`. They appear in
`trace.custom_events("name")`.

The journal is append-only. On Postgres and on SQLite a database trigger refuses any
update of a journal row.

## Replay

A trace holds the result of every call, so a run can be executed again with those calls
served from the trace instead of being made. Nothing reaches a model or a tool.

```python title="examples/quickstart/replay_a_run.py"
--8<-- "examples/quickstart/replay_a_run.py:replay"
```

```text
--8<-- "examples/quickstart/expected/replay_a_run.txt"
```

`RecordedReplay` has four uses:

| Use | How |
|---|---|
| Regression test for workflow code | `RecordedReplay(trace)`. If the code now asks for a call that is not in the recording, the run fails with `ReplayDivergenceError`, which names the call. |
| Run only the end of a long run again | `RecordedReplay(trace, until=4)` serves the first four calls and runs the rest live. |
| Ask "what if" | `RecordedReplay(trace, overrides={0: result})` replaces one result and runs live from there. |
| Try another model on the same evidence | `RecordedReplay(trace, kinds={"tool", "lookup"})` serves tool results from the recording and calls the model live. |

`match="position"` tolerates changed prompts by matching calls on their kind, name and
position only. `on_miss="live"` runs a call for real instead of failing when the
recording cannot serve it.

## Databases

SQLite is built in and needs no server. Postgres is the database for a service with
many workers or many tenants.

```python
runtime = await Runtime.open()  # HONEYGUIDE_DATABASE_URL, or the file honeyguide.db
runtime = await Runtime.open("sqlite:///runs.db")
runtime = await Runtime.open("sqlite://")  # in memory
runtime = await Runtime.open("postgresql://honeyguide:secret@localhost:5432/honeyguide")
await runtime.migrate()
```

Given no URL, `Runtime.open()` uses the database that `HONEYGUIDE_DATABASE_URL` names,
and when that is not set, the SQLite file `honeyguide.db` in the current folder, which
the command line also finds there.

`migrate()` creates or upgrades the schema. It is safe to call from several processes at
once, so every worker can call it when it starts. `Runtime.open()` calls it for a SQLite
database, which is what makes a script work with no set-up step. It does not call it for
Postgres, whose tables are usually created once per deploy by `honeyguide db migrate`;
`Runtime.open(url, migrate=True)` does it anyway, and `migrate=False` leaves SQLite
alone. A database that was never migrated says so on its first query, with the command
to run. The repository's `docker-compose.yml` starts a local Postgres:

```bash
docker compose up -d postgres
```

## Settings

`RuntimeSettings` holds the tunable behaviour of the runtime. The defaults suit
production.

```python
from honeyguide.runtime import Runtime, RuntimeSettings

runtime = await Runtime.open(url, settings=RuntimeSettings(lease_seconds=60, heartbeat_seconds=20))
```

| Setting | Default | Meaning |
|---|---|---|
| `lease_seconds` | 30 | How long a worker owns a run without renewing. A dead worker's runs are taken over after this. |
| `heartbeat_seconds` | 10 | How often a worker renews its leases. |
| `inline_wait_seconds` | 2 | Waits up to this long are waited out in the worker. Longer waits pause the run. |
| `max_call_restarts` | 5 | How often one call may be found in flight after a worker death before it is failed. |
| `max_run_restarts` | 5 | How many workers in a row may die with a run, with nothing of it finished in between, before it is failed. Below 3, a run that was only at work beside the one to blame fails soon as well. |
| `journal_inputs` | `True` | Store call inputs in the journal. Turn off to keep only their hashes. |
| `default_budget` | none | The run budget when neither the run nor the graph sets one. |
| `on_code_change` | `"warn"` | What to do when a registered version has different code than the database remembers while runs of that version have not finished. With every run finished, as while you edit a workflow and run it again, the new code is recorded and nothing is said. |
| `default_tenant` | `"default"` | The tenant of a run started without `scope=`. `None` makes the scope required ([Security model](../architecture/security.md#who-a-run-acts-for)). |

## Limits

- **A step runs at least once.** A step that was in flight when its worker died is
  executed again. A write through a [safe action](write-back.md) is checked against the
  target before it is sent again. [What happens after a crash](#what-happens-after-a-crash) has the cases.
- **Workers look at the queue; nothing calls them.** A run that becomes runnable is
  picked up at a worker's next look, 50 ms apart on average by default (`poll_interval`).
  That is the delay to expect after a signal, a timer or an approval.
- **Side by side means single calls.** A chain of calls beside another call in one node
  is refused when the node is executed again. Give each chain a node of its own. See
  [Calls side by side](#calls-side-by-side).
- **A renamed node starts over.** [Moving a run](#versions) to a version that renames the
  node it waits in executes that node from its first call.
- **The journal is kept until you prune it.** It is append-only, and only
  [`honeyguide prune`](commands.md#prune) removes the journal of runs that ended long
  ago. Run it from a scheduler; the worker does not prune on its own.
- **Postgres and SQLite are the two stores.** There is no backend on another durable
  execution engine. SQLite is for development, tests and examples.
- **The runtime does not stream.** A node gets a model's complete answer.
- **Runs over HTTP need the server.** The [HTTP API](server.md) starts, follows and
  signals runs; it is a separate service, `honeyguide serve`, next to the workers.
