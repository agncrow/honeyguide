# Execution lifecycle

A run is a row in `hg_runs` with a status, and an ordered list of events in `hg_journal`.
This page follows a run from its start to its end.

<figure class="hg-diagram">
--8<-- "docs/assets/diagrams/lifecycle.svg"
<figcaption>The statuses of a run. A run that is queued or waiting holds no worker. The five statuses on the right are final, and a failed, stopped or escalated run can be put back in the queue.</figcaption>
</figure>

## Start

`runtime.start(workflow, input, scope=...)` creates the run as `queued` and writes its
first event, `run.created`, with the input, the scope and the version of the workflow.
With an `idempotency_key`, starting the same run again returns the run that exists.
`runtime.run(...)` starts a run and executes it in the calling process, which is what
scripts and tests do. In production, workers execute it.

## Claim

A worker claims a run when one of these holds:

- it is `queued`, and its start time has come;
- it is `waiting`, and its timer is due or a signal it waits for has arrived;
- it is `running`, and the lease of the worker that runs it has expired.

The claim sets the status to `running` and gives the worker a lease, 30 seconds by
default, which the worker renews every 10 seconds. Claims are fair across tenants, and
`runtime.set_tenant_limits` caps how many runs of one tenant execute at once. The lease
carries a token: a worker that has lost its lease can no longer write to the run, so a
worker that was only slow cannot corrupt a run that another worker has taken over. Its
code can still be running until its next write or heartbeat, so a call can be made twice;
[Ownership, commits and execution](guarantees.md#ownership-commits-and-execution) says
what holds.

The worker records `run.started`, with its id and the number of the attempt. This event,
`superstep.started` and `node.started` below are written together with the run's next
write, or 50 ms later if nothing else is written by then. Each keeps the time it happened,
and each saves a round trip and a commit.

## Parallel execution cycles

A run advances in cycles that the journal calls *supersteps*:

1. `superstep.started` names the node visits that are ready.
2. The visits run side by side. Each one writes `node.started`, its calls, and
   `node.completed` or `node.failed`.
3. When every visit has finished, their updates are merged into the state by the
   reducers, the next visits are worked out from the edges, and the result is committed
   as one checkpoint, `superstep.committed`.

A graph is bounded by `max_supersteps`, 200 by default, and by its budget. A run that
reaches either ends as `stopped`.

## Waiting

A call that has to wait pauses the run: a signal or an approval that has not arrived, or a
timer, a retry delay or a rate-limit wait of more than two seconds (`inline_wait_seconds`).
The calls that the node started beside it are finished first. Then the run writes
`run.parked` with what it waits for, its status becomes `waiting`, and the worker lets go
of it.

When the timer is due or the signal arrives, a worker claims the run again. The node that
paused is executed again from its beginning. Every call it had completed is answered from
the journal, and the call that waited now gets its answer.

## Crashes

When a worker dies, nothing is written, and the started events it had not written yet are
lost with it. Its lease expires, and another worker claims the run and starts a new
attempt. The cycle that was interrupted runs again, and its calls are answered from the
journal where they completed:

| Where the worker was | What the next attempt does |
|---|---|
| After a call's result was journaled | Uses the recorded result. |
| While a call was in flight | Makes the call again. |
| While a step marked `idempotent=False` was in flight | Does not make it. The run ends as `escalated`. |
| Between the end of a node and the commit of its cycle | Does not execute the node again. |

A call that kills its worker every time is failed for good after five restarts
(`max_call_restarts`). A run that takes five workers in a row down with it, with nothing of
it finished in between, fails too (`max_run_restarts`). From the second one on it goes back
to the queue for a while before each new attempt. [Reliability guarantees](guarantees.md)
lists what holds at each point, and how it is tested.

## The end

A run ends in one of five statuses, each with its event:

| Status | Event | When |
|---|---|---|
| `completed` | `run.completed` | The graph reached `END`. The result is the final state. |
| `stopped` | `run.stopped` | A budget or `max_supersteps` was reached, or a node returned `Stop`. |
| `escalated` | `run.escalated` | A node returned `Escalate`, or an outcome could not be found out and needs an operator. |
| `failed` | `run.failed` | A node raised an error that was not retried, or whose retries ran out, or the run took five workers in a row down with it. |
| `cancelled` | `run.cancelled` | Somebody cancelled the run. |

`runtime.cancel(run_id)` cancels a queued or waiting run at once. A running run stops at
its next call. `runtime.retry(run_id)`, or `honeyguide runs retry`, puts a failed, stopped
or escalated run back in the queue: it continues from its last checkpoint, and the calls
that completed are not made again.

## Versions

A run stays on the version of the workflow it started with. A worker that does not have
that version registered hands the run back to the queue, so that a worker that has it can
take it, and a deployment can roll out while runs are in flight. `runtime.migrate_run`
moves a paused run to a new version on purpose. The
[workflows guide](../guides/workflows.md#versions) has the details.

## The events of a run

| Event | Written when |
|---|---|
| `run.created` | The run was started. |
| `run.started` | A worker began an attempt. |
| `superstep.started`, `superstep.committed` | A cycle began, and its checkpoint was committed. |
| `node.started`, `node.completed`, `node.failed` | A node visit began and ended. |
| `call.started`, `call.retry`, `call.completed`, `call.failed` | A call began, was retried, and ended. |
| `action.stage` | An action that the run proposed reached a stage of the ledger. |
| `run.parked` | The run began to wait. |
| `pin.set` | The run was pinned to a model for a task type. |
| `run.retried`, `run.migrated` | The run was put back in the queue, or moved to another version. |
| `run.completed`, `run.stopped`, `run.escalated`, `run.failed`, `run.cancelled` | The run ended. |
| `custom` | A node wrote an event of its own with `ctx.emit`. |

The journal is append-only. On Postgres and on SQLite a database trigger refuses any
update of a journal row.
