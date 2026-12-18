# Guarantees

This page says what Honeyguide 0.1.0 promises about a run, what it does not, and which
tests check each promise. The tests run in CI on every commit, on SQLite and on Postgres,
on Python 3.11 and 3.13. Some of them kill real worker processes.

!!! note "Validated, not proven in production"
    Each guarantee below is checked by the tests named next to it. 0.1.0 has not been
    load-tested and has not run in production yet. The [status page](../status.md#known-limits)
    lists the known limits.

## Runs and calls

| Guarantee | Holds when | Tested by |
|---|---|---|
| A call whose result reached the journal is not made again after a crash. The next attempt uses the recorded result. | Always. This covers steps, model calls, tool calls, look-ups, retrievals and the clock. | `test_durability.py`, `test_crash_in_processes.py`, `examples/quickstart/crash_and_resume.py` |
| A call that was in flight when its worker died is made again. Calls run *at least* once. | Always. | `test_durability.py`, `crash_and_resume.py` |
| A step marked `idempotent=False` that was in flight is not made again. The run ends as `escalated`. | The step is declared with `idempotent=False`. | `test_durability.py` |
| A node that finished before a crash is not executed again, also in a parallel branch. | Its cycle was committed, or the node's own completion was journaled. | `test_durability.py` |
| Two workers never execute the same run at once, and a worker that lost its lease cannot write to the run. | The database is shared, and clocks are within the lease time of each other. | `test_store.py` |
| A run that waits holds no worker, and its wait survives restarts. | Always. | `test_waits.py` |
| A signal sent before the run waits for it is kept, and one with the same `dedupe_key` is delivered once. | Always. | `test_waits.py` |
| A node whose code changed under a run in flight is detected. The runtime raises `NonDeterminismError` and names the call. It does not guess. | The changed code makes other calls, or calls in another order. | `test_durability.py`, `test_versioning.py` |
| A call that kills its worker every time is failed for good. | After `max_call_restarts`, five by default. | `test_durability.py` |
| The journal is never changed after it is written. | A database trigger refuses updates, on Postgres and on SQLite. | `test_durability.py` |

## Model calls and their cost

| Guarantee | Holds when | Tested by |
|---|---|---|
| A model call whose answer reached the journal is not made, or paid for, again after a crash, a retry of the run, or a resume after a wait. | Always. | `test_durability.py`, `test_routing_on_runtime.py` |
| A model call that was in flight when its worker died is made again, and the provider may bill both. | This is the at-least-once rule for calls. Nothing can find out whether the provider finished the first one. | `test_durability.py` |
| The spend ledger counts a completed call once, also when the run resumes. | The router is the model gateway. | `test_routing_on_runtime.py` |
| A run stays on the model that answered its first call of a task type. | `RuntimeSettings.pin_models` is on, which is the default. | `test_routing_on_runtime.py` |
| Budgets are checked before each model call. | The check is against an estimate, so calls that run at the same time can overshoot a budget together. | `test_budgets.py`, `test_router_cache_budget.py` |

## Governed writes

| Guarantee | Holds when | Tested by |
|---|---|---|
| An action is written once, also when its worker dies at any point of the write. | The target supports idempotency keys or conditional writes. On a target with neither, a crash is still safe, and a worker that stalls past its claim and then wakes up can send the same values a second time. | `test_plane_crash.py`, `test_crash_in_processes.py`, `examples/write-back/crash_during_a_write.py` |
| An outcome that cannot be found out is not guessed. The action ends as `needs_human`. | The target has no idempotency keys, and the record does not tell. | `test_plane_failures.py`, `test_plane_crash.py` |
| A change that needs approval is not written before a person approved that exact change. | Always. | `test_plane_approval.py` |
| An approval does not carry over to a record that changed in the meantime. The person is asked again. | The default binding. With binding to fields, an approval survives changes to other fields. | `test_plane_approval.py`, `examples/write-back/approve_a_change.py` |
| The person who asked for a change cannot approve it. | Unless `allow_self_approval` is set. | `test_plane_approval.py` |
| A kill switch stops writes on every worker. | It is checked before an action reserves its place and again just before the write. | `test_plane_guards.py`, `test_plane_approval.py` |
| Many submissions of the same action at the same time write once. | Always. | `test_plane_crash.py` |

## Tenants and data

| Guarantee | Holds when | Tested by |
|---|---|---|
| A query to memory never returns another tenant's items. | Always. On Postgres, row-level security enforces it a second time, for a role that is not a superuser and has no `BYPASSRLS`. | `test_memory_retrieval.py`, `test_row_level_security.py` |
| A handoff cannot carry a tenant or a principal. The runtime attaches both itself. | Always. A handoff class with such a field is refused when it is defined. | `test_handoff.py` |
| A run of another tenant is reported as not found, and cannot be traced or signalled. | The caller passes its `scope`, as the command line does with `--tenant`. | `test_engine.py`, `test_cli_runs.py` |

## What is not guaranteed

- **Exactly-once steps.** A step can run twice. Writes to other systems belong in actions,
  not in steps.
- **Ordering across runs.** Two runs are independent. Nothing orders their calls.
- **Isolation inside the database for runs and actions.** Row-level security covers the
  memory tables only. The other tables rely on the scope that the code passes.
- **Health shared across workers.** Cool-downs, circuit breakers and caches of the router
  live in one process, unless the workers share the [gateway service](../guides/routing.md#the-gateway-service).
- **Behaviour under load.** Throughput and latency at scale have not been measured.
