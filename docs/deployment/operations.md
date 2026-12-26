# Monitoring and troubleshooting

Everything Honeyguide knows about a run is in the database: its status, its journal, its
actions and the approvals it waits for. Monitoring is mostly a matter of asking the
database the right questions, through the command line or the same calls in code.

## What to watch

*Recommendation:* these are the signals worth an alert or a dashboard. Each can be read
per tenant.

| Signal | Why it matters | How to read it |
|---|---|---|
| Runs that `failed` or were `escalated` | A node raised an error, or the run needs a person. Nothing retries them by itself. | `honeyguide runs list --tenant <t> --status failed`, or `runtime.list_runs(scope=..., status="failed")` |
| Actions in `needs_human` | The plane would not guess the outcome of a write, or the record read back does not hold what was written. | `plane.list_actions(scope=..., state="needs_human")` |
| Approvals that wait | People decide slowly, and a request expires after 24 hours by default. | `honeyguide approvals list --tenant <t>`, or `plane.approvals.list_requests(tenant_id=..., status="pending")` |
| Kill switches | A switch that stays engaged stops writes. | `honeyguide kill-switch list` |
| Model spending | Budgets steer and refuse calls; spending shows what is coming. | `DbSpendLedger(db).spent(tenant_id=..., since=...)` and `.by_model(...)` |
| Runs that wait | A run waiting long past its time points at a missing signal. | `honeyguide runs list --tenant <t> --status waiting`; `runs show` names the signals and the time it is due |
| The gateway service | Workers cannot reach models without it. | `GET /v1/health`; a caller with a key also gets a report per provider |

## Logs

Honeyguide logs through Python's `logging` module, under `honeyguide.runtime`,
`honeyguide.actions` and `honeyguide.routing` and the modules below them. Configure
handlers and levels as for any other library. A warning about changed workflow code, for
example, comes from `honeyguide.runtime`.

## Traces

A run's journal is its trace. `honeyguide trace export <run id> --tenant <t> -o run.json`
writes it to a file, `honeyguide trace view` turns that file into a page, and
`trace.to_otlp()` converts it for an OpenTelemetry backend. `honeyguide worker` and
`honeyguide serve` send the trace of every run that ends to an OpenTelemetry collector
when `OTEL_EXPORTER_OTLP_ENDPOINT` is set. [Debugging and tracing](../guides/debugging.md#logs-and-spans)
walks through each.

## Troubleshooting

| What you see | What it usually means | What to do |
|---|---|---|
| `the Postgres backend needs asyncpg` | The `postgres` extra is not installed. | Install the [`postgres` extra](../getting-started/installation.md#extras). |
| `permission denied for table hg_...` | The tables were created by another role than the one connecting now. | Run the migrations as the role the workers use, or grant that role the tables. |
| Memory queries see other tenants when you query the tables by hand | You are connected as a superuser or a role with `BYPASSRLS`, to which row-level security does not apply. | Connect as the role from [A role for Honeyguide](database.md#a-role-for-honeyguide). |
| A run stays `queued` | No worker has the workflow, in this version, registered; or the tenant is paused or at its limit of runs at once. | Start a worker with the application, register the version, or check `set_tenant_limits`. |
| A worker logs that a workflow `has different code than the version recorded` | The code of a version changed without a new version number. Runs in flight may fail with `NonDeterminismError`. | Give the changed workflow a new version. See [Deploying new code](workers.md#deploying-new-code). |
| Runs are taken over although their worker is alive | The worker blocked its event loop for longer than the lease, so it could not renew it. | Move slow synchronous code to a thread, or raise `lease_seconds`. |
| Runs fail with `WorkerCrashLoop` | Five workers in a row stopped while they executed the run or one of its calls. The process ran out of memory, or the code ended it or blocked the event loop. | Look at how the workers ended at those times, and at the node that the error names. If the workers died of something else, such as a node of the cluster that went away, `honeyguide runs retry` puts the run back. |
| Memory does not use vector search | pgvector was not installed when the migrations ran. | Create the extension as a superuser and run the migrations again. With `vector_backend="pgvector"` a missing extension is an error instead. |
| Writes end as `blocked` | A kill switch is engaged, a blast-radius cap was reached, or throttles held the write for too long. | `honeyguide kill-switch list`; the action's history gives the reason. |
| `api_key does not belong in a configuration file` | A key was written into a router configuration file. | Put it in an environment variable and name that in `api_key_env`. |

The [debugging guide](../guides/debugging.md#common-problems) covers problems inside a
run: waits, budgets, escalations and failed model calls.
