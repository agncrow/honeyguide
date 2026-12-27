# Reliability guarantees

This page says what Honeyguide 0.4.0 promises about a run, what it does not, and which
tests check each promise. The tests run in CI on every commit, on SQLite and on Postgres,
on Python 3.11 and 3.13. Some of them kill real worker processes.

!!! note "Validated, not proven in production"
    Each guarantee below is checked by the tests named next to it. 0.4.0 has been
    load-tested on one machine only ([Load tests](../deployment/load-tests.md)) and has not
    run in production yet. The [status page](../status.md#known-limits) lists the known
    limits.

## Runs and calls

| Guarantee | Holds when | Tested by |
|---|---|---|
| A call whose result reached the journal is not made again after a crash. The next attempt uses the recorded result. | Always. This covers steps, model calls, tool calls, look-ups, retrievals and the clock. | `test_durability.py`, `test_crash_in_processes.py`, `examples/quickstart/crash_and_resume.py` |
| A call that was in flight when its worker died is made again. Calls run *at least* once. | Always. | `test_durability.py`, `crash_and_resume.py` |
| A step or a tool marked `idempotent=False` that was in flight is not made again. The run ends as `escalated`. | The step or tool is declared with `idempotent=False`. | `test_durability.py`, for a step; a tool goes through the same check |
| A node that finished before a crash is not executed again, also in a parallel branch. | Its cycle was committed, or the node's own completion was journaled. | `test_durability.py` |
| Only one worker holds the lease of a run at a time. | The workers share the database. | `test_store.py` |
| A worker that lost its lease cannot change the run: every write to the journal, the checkpoint and the pins names the lease and its token, each new claim raises the token, and a write with an old token is refused, also when it shares a commit with the writes of other runs. | The workers share the database. | `test_store.py` |
| A run whose worker died is taken over by another worker and continues from the journal. | Once the lease has expired, 30 seconds after the last heartbeat by default, by the clock of the worker that takes the run over. Keep the workers' clocks in sync. | `test_crash_in_processes.py`, `crash_and_resume.py` |
| A database that is away for a moment fails no run. The run is handed back, or its lease runs out, and it continues from the journal. Node code cannot catch the error and go on. | Once the database is back. | `test_outages.py` |
| A run that waits holds no worker, and its wait survives restarts. | Always. | `test_waits.py` |
| A signal sent before the run waits for it is kept, and one with the same `dedupe_key` is delivered once. | Always. | `test_waits.py` |
| A node whose code changed under a run in flight is detected. The runtime raises `NonDeterminismError` and names the call. It does not guess. | The changed code makes other calls, or calls in another order. | `test_durability.py`, `test_versioning.py` |
| A call that kills its worker every time is failed for good. | After `max_call_restarts`, five by default. | `test_durability.py` |
| A run that kills its worker every time, or keeps it from renewing its lease, fails. | After `max_run_restarts` workers in a row, five by default, with nothing of the run finished in between. | `test_crash_loops.py`, `test_crash_loops_in_processes.py` |
| The journal is never changed after it is written. | A database trigger refuses updates, on Postgres and on SQLite. | `test_durability.py` |

## Ownership, commits and execution

A lease makes one worker the owner of a run. It does not stop code that is already
running elsewhere. Three things are worth telling apart:

| Property | Holds? | How |
|---|---|---|
| Exclusive ownership | Yes | A claim is one transaction that checks again that the run is free, so two workers cannot both win it. A run with a lease is free again only once the lease has expired. |
| Exclusive commit authority | Yes | Every write to the run checks the lease holder and its token. A worker that lost its lease gets `LeaseLostError` at its next write, and nothing it does after that reaches the journal. |
| Exclusive execution | No | A worker that stalled, for example in a long pause or behind a broken network, can still be running a node when another worker takes the run over and runs the same node. The stalled worker stops at its next write, or at its next heartbeat, which cancels the run's task. A plain-function tool already running in a thread runs to its end. |

So a model call, a tool call or a step can run twice: once in the stalled worker and once
in the worker that took over. Only the second one's result is recorded. That is the same
at-least-once rule as for a crash, and it is why writes to other systems belong in
actions, whose protection is described below, and why a tool with side effects should
either be safe to repeat or be marked `idempotent=False`.

## Model calls and their cost

| Guarantee | Holds when | Tested by |
|---|---|---|
| A model call whose answer reached the journal is not made, or paid for, again after a crash, a retry of the run, or a resume after a wait. | Always. | `test_durability.py`, `test_routing_on_runtime.py` |
| A model call that was in flight when its worker died is made again, and the provider may bill both. | This is the at-least-once rule for calls. Nothing can find out whether the provider finished the first one. | `test_durability.py` |
| The spend ledger counts a completed call once, also when the run resumes. | The router is the model gateway. | `test_routing_on_runtime.py` |
| A run stays on the model that answered its first call of a task type. | `RuntimeSettings.pin_models` is on, which is the default. | `test_routing_on_runtime.py` |
| Budgets are checked before each model call. | The check is against an estimate, so calls that run at the same time can overshoot a budget together. | `test_budgets.py`, `test_router_cache_budget.py` |

## Writes to other systems

No framework can make a write to an arbitrary outside system happen exactly once. What
the action plane can promise depends on what the target offers, which its connector
declares in `ConnectorCapabilities`. After a crash or a lost response, the plane first
finds out whether the write was applied (it *reconciles*) and never finds out by sending
the write again.

| What the target offers | How an unknown outcome is settled | A worker that stalls past its claim and then sends its write | Tested by |
|---|---|---|---|
| Idempotency keys that can be looked up | The plane asks the target whether a write with the action's key was applied. | The target recognises the key and answers with the first receipt. | `test_plane_failures.py`, `test_plane_crash.py` |
| Idempotency keys | The plane reads the record. A write it cannot place is sent again with the same key, which the target applies at most once. | The same. | `test_plane_failures.py`, `test_plane_crash.py` |
| Conditional writes | The plane reads the record back and compares the fields it writes. If they still hold the old values, the change is previewed and decided again, then sent with the version just read. | The late write names a version that no longer exists, and the target refuses it. | `test_plane_failures.py`, `test_plane_crash.py` |
| Neither | The plane reads the record back and compares the fields. | The same values can be written a second time. The record ends up right, but the target sees two writes. | `test_plane_crash.py` |
| Any target, when the record cannot tell | Nothing is guessed. The action ends as `needs_human`, and a person settles it. A create without a key and without a chosen id is never sent a second time. | | `test_plane_failures.py`, `test_plane_crash.py` |

A worker that *dies* at any point of a write never causes a second write, on any kind
of target: the action is written once, or, for a create the plane cannot check, handed
to a person. `test_plane_crash.py` checks this for every kind of target, and
`test_crash_in_processes.py` by killing real worker processes. The difference between
the rows above is a worker that *stalls* and wakes up later.

| Guarantee | Holds when | Tested by |
|---|---|---|
| A change that needs approval is not written before a person approved that exact change. | Always. | `test_plane_approval.py` |
| An approval does not carry over to a record that changed in the meantime. The person is asked again. | The default binding. With binding to fields, an approval survives changes to other fields. | `test_plane_approval.py`, `examples/write-back/approve_a_change.py` |
| The person who asked for a change cannot approve it. | Unless `allow_self_approval` is set. | `test_plane_approval.py` |
| A kill switch stops writes on every worker. | It is checked before an action reserves its place and again just before the write. | `test_plane_guards.py`, `test_plane_approval.py` |
| Many submissions of the same action at the same time write once. | Always. | `test_plane_crash.py` |
| An action ends as `failed`, `blocked` or `expired`, or in another state that says that nothing was written, only when that is known. An action whose answers were all lost ends as `needs_human`. | Always. An action with several writes says which of them it made. | `test_plane_lost_answers.py`, `test_several_writes.py` |
| Shadow mode writes nothing, also not what was approved before it was turned on. | It is looked at when an action is decided and again just before the write. | `test_plane_lost_answers.py` |

## Tenants and data

| Guarantee | Holds when | Tested by |
|---|---|---|
| A query to memory never returns another tenant's items. | Always. On Postgres, row-level security enforces it a second time, for a role that is not a superuser and has no `BYPASSRLS`. | `test_memory_retrieval.py`, `test_row_level_security.py` |
| A handoff cannot carry a tenant or a principal. The runtime attaches both itself. | Always. A handoff class with such a field is refused when it is defined. | `test_handoff.py` |
| A run of another tenant is reported as not found, and cannot be traced or signalled. | The caller passes its `scope`, as the command line does with `--tenant`. | `test_engine.py`, `test_cli_runs.py` |

## What is not guaranteed

- **Exactly-once steps and tools.** A step or a tool can run twice, after a crash or in a
  worker that lost its lease. Writes to other systems belong in actions, not in steps or
  tools.
- **Exclusive execution.** A lease decides who may write to a run, not where code is
  still running. See [Ownership, commits and execution](#ownership-commits-and-execution).
- **Exactly-once effects on any target.** On a target with neither idempotency keys nor
  conditional writes, a stalled worker can write the same values twice. A write whose
  response was lost, after which someone set the fields back to their old values, looks
  like a write that never arrived, and without idempotency keys it is sent again.
- **Ordering across runs.** Two runs are independent. Nothing orders their calls.
- **Isolation inside the database for runs and actions.** Row-level security covers the
  memory tables only. The other tables rely on the scope that the code passes.
- **Health shared across workers.** Cool-downs, circuit breakers and caches of the router
  live in one process, unless the workers share the [gateway service](../guides/routing.md#the-gateway-service).
- **Throughput and latency.** The [load tests](../deployment/load-tests.md) measured them
  on one machine. Those numbers describe that machine; none of them is a promise.
