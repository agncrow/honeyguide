# RFC 0004: The trace record

| | |
|---|---|
| Status | Accepted |
| Schema version | `honeyguide.trace/v1` |
| Code | `honeyguide.core.journal`, `honeyguide.core.trace` |
| Guide | [Durable workflows](../guides/workflows.md#traces) |

## Summary

Everything a run does is recorded once, in order, in its journal. A *trace* is a run's
header together with its journal events. This RFC fixes that record: the header, the
event envelope, the event types and what their payloads hold, and the rules a writer and
a reader follow.

## Why this needs a contract

The same record serves five purposes. The runtime resumes a run from it after a crash.
An auditor reads from it what an agent did and why. A developer debugs with it. A replay
answers a run's calls from it. An evaluation takes it as its case. Tools outside the
runtime read it too, for example a trace viewer or an exporter to OpenTelemetry. One
record can only serve all of them if its format is fixed.

## The record

```json
{
  "schema_version": "honeyguide.trace/v1",
  "run": { "...": "the run header" },
  "events": [ { "...": "journal events, in order" } ]
}
```

`Trace.to_json()` writes this record and `Trace.from_json()` reads it. A complete
example, the trace of a run with two nodes, one lookup, one handoff and one governed
write:

??? example "A complete trace"

    ```json
    --8<-- "docs/rfcs/examples/trace.json"
    ```

## The run header

| Field | Meaning |
|---|---|
| `run_id` | The run's id. |
| `tenant_id`, `principal`, `account_id` | Who the run acts for. Set from the authenticated request that started it. |
| `workflow`, `workflow_version` | The workflow and the version the run is pinned to. |
| `status` | `queued`, `running`, `waiting`, `completed`, `failed`, `stopped`, `escalated` or `cancelled`. The last five are final. |
| `mode` | `live`, `shadow`, `eval` or `replay`. |
| `input` | What the run was started with. |
| `state` | The state as of the last committed step. |
| `result`, `error` | The final state, or the error of a run that failed. |
| `pins` | The versions the run is pinned to, such as prompts and models. |
| `budget`, `usage` | The run's limits and what it has spent. |
| `tags`, `parent_run_id`, `idempotency_key` | Labels, the run that started this one, and the key that makes its start idempotent. |
| `superstep`, `attempts` | The number of the next step, and how often a worker has taken the run up. |
| `wake_at`, `waiting_on` | For a parked run: when it wakes, and the signals it waits for. |
| `created_at`, `started_at`, `ended_at`, `updated_at` | Times in seconds since the epoch. |

## The event envelope

Every event has the same six fields:

| Field | Meaning |
|---|---|
| `run_id` | The run the event belongs to. |
| `seq` | The event's position in the run's journal. It starts at 1 and has no gaps. |
| `ts` | When it was written, in seconds since the epoch. |
| `type` | The event type, from the table below. |
| `visit` | The node visit the event belongs to, or `null` for an event of the run itself. |
| `payload` | An object whose keys depend on the type. |

## Event types

Events of the run:

| Type | Payload |
|---|---|
| `run.created` | `workflow`, `workflow_version`, `code_hash`, `input`, `mode`, `tags`, `budget`, `parent_run_id` |
| `run.started` | `worker`, `attempt`. Written each time a worker takes the run up. When the worker before it died: `takeovers`, how many in a row have, with nothing of the run finished in between, and `delay`, the seconds that the run then waits in the queue first. |
| `run.parked` | `wake_at`, `signals`, `reason` |
| `run.completed` | `result` |
| `run.failed` | `error` |
| `run.stopped` | `reason` |
| `run.escalated` | `reason` |
| `run.cancelled` | empty |
| `run.retried` | `discard_in_flight` |
| `run.migrated` | `from`, `to`, `code_hash` |
| `pin.set` | `key`, `value` |

Events of a step and of a node visit:

| Type | Payload |
|---|---|
| `superstep.started` | `superstep`, `tasks` (the visits that are due), `resumed` |
| `superstep.committed` | `superstep`, `state`, `next` (the visits of the next step), `handoffs` |
| `node.started` | `node`, `kind`, `superstep`, `attempt`, `source`, `handoff` |
| `node.completed` | `node`, `update`, `goto`, `handoff`, `terminal`, `taint`, `usage` |
| `node.failed` | `node`, `error` |

Events of a call. A call is anything a node does that has an effect or an answer that
could differ the next time: a step, a model call, a tool call, a read, a write, a wait.

| Type | Payload |
|---|---|
| `call.started` | `call`, `kind`, `name`, `input_hash`, `attempt`, and `input` unless inputs are not journaled |
| `call.retry` | `call`, `attempt`, `error`, `delay`, and `parked`: whether the run waits for the retry without a worker |
| `call.completed` | `call`, `output`, `duration_ms`, `meta` |
| `call.failed` | `call`, `error` |
| `action.stage` | `call`, `action_id`, `stage`, `state`, and the data of that stage. See [RFC 0001](0001-action-contract.md#states-in-the-ledger). |
| `custom` | `name`, `n`, `payload`. Written by `ctx.emit`. |

`taint.released` is reserved. Nothing writes it yet.

The `kind` of a call is one of `step`, `model`, `tool`, `action`, `lookup`, `query`,
`retrieve`, `remember`, `timer`, `signal`, `time` and `subgraph`. `call` is the position
of the call within its visit, starting at 1. A visit id and a call number together name
one call for the whole life of the run.

An `error` is an object with `type`, `message` and `details`.

## Rules for writers

1. The journal is append-only. An event is never changed or removed.
2. An event is written in the same transaction as the change it describes. A step's
   checkpoint and its `superstep.committed` event are stored together or not at all.
3. A call is journaled as started before it runs and as completed after it returns. A
   call that has a `call.started` and no end was in flight when its worker stopped.
4. A call's `input_hash` is the SHA-256 of the canonical JSON of its input. It is always
   written, also when the input itself is not.
5. Call inputs, and the run's input in `run.created`, pass through the runtime's
   redactor before they are written. Outputs are stored as they are, because a resumed
   run needs them. `Trace.redacted()` masks the whole record for export.
6. Everything in a payload is JSON. Times are numbers, in seconds.

## Rules for readers

1. Events of one visit are in order. Events of visits that ran in parallel interleave
   differently from run to run. A reader that compares runs orders calls by visit and
   call number, never by `seq`. `Trace.ordered_calls()` does that.
2. A reader ignores event types and payload keys it does not know.
3. A node visit that was executed again after a crash has more than one `node.started`,
   and its calls may have more than one `call.started`. The `attempt` in the payload
   counts them. A call has at most one `call.completed`.
4. Views are derived from the events and never stored: calls, visits, the trajectory,
   handoffs, actions, usage and spans. Two readers that follow this RFC derive the same
   views.

## Comparing and replaying

Two traces took the same path if their calls, in canonical order, have the same node,
kind, name, input hash and status. `Trace.first_divergence()` reports the first call at
which two traces differ, and `Trace.fingerprint()` is a hash of the whole path that does
not depend on times or ids.

Both also compare what each call returned, without the parts that are different every
time a call is made. `CallView.result` is the part that counts:

| Call | Compared | Not compared |
|---|---|---|
| Model call | The text, the tool calls by name and arguments, the structured answer and the finish reason. | Usage, cost, latency, the model that answered, the route and the ids of tool calls. |
| Action | The action, its status, the reasons, the policy decision and the change: connector, object type, record, operation and the fields with their old and new values. | The ids of the action and of the approval, the receipt, the record version and the number of attempts. |
| Every other call | The whole output. | |

So a model that gives the same answer in another time agrees with the recording, and a
write of the same change made in another run agrees with the recorded write.

A replay starts a run in `replay` mode and answers each call from a recorded trace by
its visit, call number and input hash. A trace is therefore also a test case: the
recorded answers are the fixture, and the path is the expectation.

## Not covered

Export to OpenTelemetry is a view of this record (`Trace.spans()`), and its attribute
names follow the OpenTelemetry conventions for generative AI, which are still changing.
They are not part of this contract. How a trace becomes an evaluation case is part of
[RFC 0005](0005-evaluation-records.md).
