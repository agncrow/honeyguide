# Workers and scaling

A worker is a process that executes runs. It claims runnable runs from the queue in the
database, executes them, and renews a lease on each run while it works. Workers also do
the action plane's housekeeping and start scheduled runs.

## Starting a worker

With the command line, name your application and the database:

```bash
export HONEYGUIDE_APP=myapp.main:build_app
export HONEYGUIDE_DATABASE_URL=postgresql://honeyguide_app:...@db/honeyguide
honeyguide worker --concurrency 8
```

The application is a function that takes the opened database and returns a `Runtime`
with your workflows registered, or an object with a `runtime` and a `plane`. The
[commands page](../guides/commands.md#setup) shows one. In a process of your own,
`runtime.worker()` returns the same worker; [Workers](../guides/workflows.md#workers) in
the workflows guide has the code.

| Option | Default | Meaning |
|---|---|---|
| `--concurrency` | 8 | Runs executed at a time. |
| `--workflow` | all | Only take runs of this workflow. May be given again. |
| `--poll-interval` | 0.05 | Seconds between two looks at the queue. |
| `--claim-batch` | 8 | Most runs taken from the queue at one look. |
| `--grace` | 20 | Seconds the active runs get to reach a checkpoint when the worker stops. |
| `--no-sweeps` | | Leave the action plane's housekeeping to other processes. |
| `--no-schedules` | | Leave starting scheduled runs to other workers. |

The [commands page](../guides/commands.md#worker) lists every option.

## Running many

Any number of workers can share one database. On Postgres a worker claims runs with
`FOR UPDATE SKIP LOCKED`, so two workers never take the same run and do not wait for each
other. Claiming is fair across tenants: one tenant with a large backlog does not starve
the others.

- `runtime.set_tenant_limits(tenant_id, max_concurrency=..., weight=...)` limits how many
  runs of one tenant execute at once, or pauses a tenant.
- `--workflow` limits a worker to the workflows it names. A worker only ever takes runs
  of workflows its application registered.
- Each fire time of a schedule is taken by exactly one worker. A schedule that was due
  several times while no worker ran fires once.

A run that waits for a person, a timer or a signal holds no worker, so the number of
workers depends on how many runs execute at the same moment, not on how many are open.

*Recommendation:* run at least two workers on different hosts, so that one can take over
when the other dies, and size `--concurrency` and the connection pool together (see
[Connections](database.md#connecting)). [Load tests](load-tests.md) shows how many runs
four workers and one database carried on one machine, and what limited them.

Workers look at the queue about every 50 ms by default, at slightly random moments so
that workers started together do not look at the same time; nothing wakes them sooner. A
run started by your application therefore begins within about 75 ms. At each look a
worker takes at most `--claim-batch` runs, 8 by default, and looks again soon after a
full batch. A burst of runs is thus spread over the workers instead of going to the first
one that looks, and runs that start together do not run in step in one worker, where
each would wait for the work of the others at every step.

## Stopping a worker

A worker stops on Ctrl-C or SIGTERM. It stops claiming, gives its active runs up to
`--grace` seconds to reach a checkpoint, and hands back what is left. Another worker
continues those runs from their last checkpoint. The worker keeps the leases of its active
runs until then, so `--grace` may be longer than a lease. The worker in
`honeyguide serve --worker` stops in the same way, with 20 seconds.

*Recommendation:* give the process manager a longer timeout than `--grace` before it
kills the process, for example `terminationGracePeriodSeconds` in Kubernetes.

## When a worker dies

A worker renews the leases of the runs it is executing every 10 seconds. When it dies, its
leases run out after 30 seconds and other workers take the runs over. Workers look for such
runs every 5 seconds or so, a sixth of the lease, because such a look reads every running
run. The first worker to look takes them a batch at a time and looks again soon while it
finds full batches, so it can take all the runs of a dead worker within a second. A worker
that lost a lease cannot write to the run any more, so one that was only slow cannot
spoil a run that another worker took. Its code may still be running until its next
write or heartbeat, so a call can be made twice ([Ownership, commits and execution](../architecture/guarantees.md#ownership-commits-and-execution)).
[Reliability guarantees](../architecture/guarantees.md) lists what holds after a crash, and
`RuntimeSettings(lease_seconds=..., heartbeat_seconds=...)` changes the times.

A worker that blocks its event loop for longer than the lease, for example with slow
synchronous code in a node, cannot renew its leases either, and its runs are taken over.
Run such code in a thread, or raise `lease_seconds`.

A run that takes five workers in a row down with it fails, so one that uses up the memory
does not stop your workers for good. The workers log a warning, `2 workers in a row stopped
while they executed ...`, each time they let such a run wait before its next try, and an
error when it fails. See
[What happens after a crash](../guides/workflows.md#what-happens-after-a-crash).

## Deploying new code

A run finishes on the version of the workflow it started with. When you deploy a new
version:

1. Give the graph a new version, `Graph("lead_assignment", LeadState, version="2")`, and
   keep registering the old one in the workers.
2. Roll out the workers. New runs start on the highest version. A worker that does not
   have a run's version hands the run back after five seconds, for a worker that has it.
3. When no run of the old version is queued, running or waiting any more, stop
   registering it. `honeyguide runs list --tenant <tenant> --workflow <name> --json` shows
   the `workflow_version` of each run.

If the code of a registered version changes without a new version number, the runtime
notices and, by default, logs a warning. `RuntimeSettings(on_code_change="error")` refuses
to start instead. [Versions](../guides/workflows.md#versions) covers moving a paused run
to a new version on purpose.
