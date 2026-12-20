# Debugging and tracing

Everything a run did is in its journal, so finding out what happened is reading that
record: where the run stands, which calls it made, what each call was given and gave
back, and where it took another path than a run you trust. Nothing on this page needs a
service besides the database. The pages it shows are single HTML files.

## Where a run stands

```console
$ honeyguide runs list --tenant acme --status waiting
$ honeyguide runs show <run id> --tenant acme
```

`runs show` prints the status, the workflow and its version, what the run has used, its
error or its result, and the signals a waiting run waits for. With `--json` it prints the
whole record, including `wake_at`, the time at which a waiting run is due again. In
Python, `runtime.get(run_id)` returns the same as a `RunRecord`. The
[CLI reference](commands.md#runs) lists the options.

## What a run did

`honeyguide trace export` writes the trace of a run to a JSON file, the whole record in
one file. `honeyguide trace show` prints its calls:

```console
$ honeyguide trace export <run id> --tenant acme -o L-1005.json
$ honeyguide trace show L-1005.json
run run_01a289d74cfe7aa5b4d3548526ddff3d: lead-assignment 1, completed
12 calls, 4 model calls, 1 tool call, 2,166 tokens, $0.0060, 32 ms

 #  node       call                           status      time
 1  qualifier  retrieve memory                completed   0 ms
 2  qualifier  model lead_qualification       completed   1 ms  small · 486 tokens · $0.0001 · asks for company_profile
 3  qualifier  tool company_profile           completed   0 ms
 4  qualifier  model lead_qualification       completed   0 ms  small · 542 tokens · $0.0001 · asks for handoff_to_shortlist
 5  shortlist  action lead.set_qualification  completed   6 ms  succeeded
 6  shortlist  lookup crm:Lead                completed   0 ms
 7  shortlist  query crm:User                 completed   0 ms
 8  assigner   retrieve memory                completed   1 ms
 9  assigner   model lead_assignment          completed   1 ms  large · 545 tokens · $0.0030 · asks for propose_lead__assign_owner
10  assigner   action lead.assign_owner       completed  12 ms  succeeded
11  assigner   model lead_assignment          completed   1 ms  large · 593 tokens · $0.0028
12  wrap_up    lookup crm:Lead                completed   0 ms
```

This is a recorded run of the [reference application](../examples/lead-assignment.md),
`examples/lead-assignment/evals/traces/L-1005.json`. It is the lead whose web form
carries planted instructions.

`honeyguide trace view L-1005.json -o L-1005.html` writes the same run as a page. Each
call opens to show what went in and what came back.

![One run of the reference application: twelve calls in four node visits, each with its status, its time and a bar on a common time axis](../assets/trace-view.png)

In Python, `runtime.trace(run_id)` returns the same record as a `Trace`, with the
trajectory, the calls, the usage and the final state. The
[workflows guide](workflows.md#traces) lists its methods.

## Why a write waited, or did not happen

A governed write records every stage of its way in the action ledger, and the stages of a
write that a run proposed are in the run's journal as well. On the page of a run, the
call of the action shows them:

![The call of the action lead.assign_owner, opened: its ledger went from proposed through decided to approval_requested, then approved, reserved, executing, written and verified](../assets/trace-action-ledger.png)

The result of the call holds the policy decision, the exact change and the receipt of the
write. In the trace file of this run it reads:

```json
{
  "status": "succeeded",
  "decision": {
    "effect": "require_approval",
    "reasons": [
      "the data behind this proposal was flagged as a suspected prompt injection"
    ],
    "rule_ids": ["suspected-injection"],
    "approvers": ["role:approver"],
    "required_approvals": 1,
    "engine": "default"
  },
  "diff": [
    {"field": "OwnerId", "before": null, "after": "chiara"},
    {"field": "RoutingReason", "before": null, "after": "Chiara Russo covers the lead and has the fewest open leads (5)."},
    {"field": "Status", "before": "new", "after": "working"}
  ]
}
```

The write waited because policy saw where the data behind the proposal came from: a web
form with planted instructions. A person approved the change, and it was written once.

For an action outside a run, `plane.history(action_id)` returns the same stages, and
`honeyguide approvals list` shows what waits for a decision. The
[safe actions guide](write-back.md#looking-at-the-ledger) has the calls.

## A run that a worker did not finish

When a worker dies, the next worker starts a new attempt of the run, and the journal shows
both. This run is from [Crash recovery](../tutorials/crash-recovery.md): the first worker
was killed while the step `reserve_stock` was in flight.

![The journal of the run: attempt 1 of the run starts the node and the call reserve_stock, then attempt 2 by another worker starts the same node and the same call again, and the call completes](../assets/trace-resumed.png)

Rows 2 to 5 are the first worker: the run, the node and call 1 started, and nothing
completed. Two seconds later, when its lease had expired, another worker started attempt
2 of the run, executed the node again, and call 1 completed. A call that has a
`call.started` and no `call.completed` in one attempt was in flight when that attempt
ended.

## Where two runs differ

`honeyguide trace diff` says where two runs first differ, and with `-o` writes the
comparison as a page. Runs are compared by what was asked, answered and written, so a run
that took longer, or cost a little more, is no difference.

```console
$ honeyguide trace diff L-1001.json L-1005.json
The runs differ from call 1 (qualifier / memory): different input.
```

![A recorded run and its replay side by side: the first four calls are the same and the fifth, a write, is marked as the first difference](../assets/trace-diff.png)

The command ends with exit code 0 when the runs are the same and 1 when they differ.

## Run it again on today's code

`honeyguide replay` runs a recorded run again with every call answered from the
recording, and says where today's code asks for something else. Nothing reaches a model,
a tool or a system of record.

```console
$ honeyguide replay L-1001.json
replayed run run_01a289f9e33271f08e43fb7ee064eb5f as run_01a289fa18e37cac92e882613bad8d6c: completed
  12 calls answered from the recording, 0 made live
  same path and same results as the recording
```

`--mode evidence` answers the tools and look-ups from the recording and asks the models
again, which shows what a new prompt or model does on the same evidence. The
[CLI reference](commands.md#replay) covers both modes, and the
[workflows guide](workflows.md#replay) covers replay in Python, including a replay that
serves only the first calls of a run and one that replaces a single result.

## Common problems

| What you see | What it usually means | What to do |
|---|---|---|
| A run stays `queued` | No worker is running that has this workflow, in this version, registered. | Start a worker with the application, or register the version in the worker. |
| A run stays `waiting` | It waits for a signal, an approval or a timer. `runs show` names the signals, and `wake_at` is the time it is due. | Send the signal, decide the approval, or wait for the time. |
| `NonDeterminismError` | The node's code now makes other calls, or calls in another order, than the journal records for it. | Route anything that can differ between two executions through the context: `ctx.now()`, `ctx.random()`, a step. To execute the interrupted cycle from scratch, `honeyguide runs retry <run id> --discard-in-flight`. |
| The run is `stopped` | A budget or a step limit was reached, or a node returned `Stop`. | The trace has the reason; an agent's budget is in an `agent.budget_exhausted` event. |
| The run is `escalated` | A node returned `Escalate`, a step marked `idempotent=False` was in flight when its worker died, or the outcome of a write could not be found out. | Look at the reason in the trace. After the fix, `honeyguide runs retry <run id>`. |
| A model call failed | The provider was unreachable, refused the key, or every model failed. | [Model providers](real-models.md#when-a-call-fails) lists the cases. |

## Logs and spans

Honeyguide logs through the standard `logging` module, under the names
`honeyguide.runtime`, `honeyguide.actions` and `honeyguide.routing` and the modules
below them.

`trace.to_otlp()` returns a run as an OpenTelemetry trace in the OTLP/JSON format, with
spans for the run, its node visits and its calls, following the OpenTelemetry conventions
for generative AI. The spans carry names, times, models, token counts and costs, but no
inputs, outputs or prompts.

`honeyguide worker` and `honeyguide serve` send the trace of every run that ends to an
OpenTelemetry collector when `OTEL_EXPORTER_OTLP_ENDPOINT` is set:

```console
$ export OTEL_EXPORTER_OTLP_ENDPOINT=http://localhost:4318
$ export OTEL_SERVICE_NAME=lead-router
$ honeyguide worker
worker started: lead-assignment; up to 8 runs at a time. Stop it with Ctrl-C.
sending the traces of runs that end to http://localhost:4318/v1/traces
```

They read the standard variables: `OTEL_EXPORTER_OTLP_TRACES_ENDPOINT` for a full URL,
`OTEL_EXPORTER_OTLP_HEADERS` for a key the collector wants (`x-api-key=...`),
`OTEL_EXPORTER_OTLP_COMPRESSION=gzip`, `OTEL_RESOURCE_ATTRIBUTES`, and
`OTEL_SDK_DISABLED=true` to turn it off. Honeyguide speaks OTLP over HTTP with JSON, so
point it at the collector's HTTP port, 4318 by default, not its gRPC port. With several
workers, one of them sends each trace. A collector that is down gets the traces when it is
back, retried as webhooks are for about a day; one that refuses a trace is not asked
again. In your own service, pass an `OtlpExporter` from `honeyguide.server` to
`api_app(..., targets=[...])`.

A trace holds what the run read and wrote, including what people typed and what models
answered. `--redact` on the trace commands, and `trace.redacted()` in Python, mask
secrets first. Read a trace before it leaves your hands.
