# Load tests

This page gives the results of Honeyguide's load tests: how many runs one Postgres
database and four workers carried, how much time the framework added to each step, and
what happened to the runs when workers were killed under load. The tests ran on one
machine with four CPU cores, which Postgres, the workers and the load generator shared.
The numbers show where the limits of such a machine are and how Honeyguide behaves at
them. They are not a forecast for a production deployment, where Postgres has a host of
its own. The harness is in `scripts/loadtest/`, so the tests can be run again on other
hardware: see [Run them yourself](#run-them-yourself).

The figures come from the code on `main` after version 0.1.1, with the changes that the
[changelog](../project/changelog.md) lists under *Unreleased*.
[Before and after](#before-and-after) compares them with the same tests on 0.1.1.

## What the tests found

- **No run was lost or finished twice.** All 99,074 runs of the eleven tests below
  completed, including the runs whose workers were killed with `SIGKILL` while they
  executed. In the reference application, no lead got its CRM write twice and none went
  without it.
- **The framework's time per step** was 6 ms at the median with one run at a time, and 11
  and 14 ms with 100 and 500 runs open, against 58 and 209 ms in 0.1.1. At the 95th
  percentile it was 21 and 32 ms, against 157 and 854 ms. With model calls whose times
  vary, as real ones do, the median was 4 and 8 ms. The design target, under 10 ms per
  step at the 95th percentile, is met only with one run at a time and supersteps that
  make one call: the agent's superstep, with three calls, took 15 ms at the 95th
  percentile, and under load the 95th percentile was 21 to 65 ms with 100 to 1,000 runs
  open.
- **307 runs a second** with 1,000 runs open, for a workflow of three model calls, with
  the machine 63% busy. 0.1.1 carried about 110 to 130 a second at most. A burst of 5,000
  runs had finished 14 seconds after the first one started, against 38 seconds.
- **5,000 runs executed at the same time** on four workers and one database, with model
  calls that took 20 seconds each, and the machine was 28% busy (60% in 0.1.1). The time
  per step was 10 ms at the median.
- **60.9 runs a second for the reference application**, which uses all five areas in
  every run, against 36 in 0.1.1. The machine was then 95% busy, so each step also waited
  for the CPU: the time per step was 202 ms at the median. A third of a worker's time
  went to the action plane: see [Where the time goes](#where-the-time-goes).
- **The runs of a killed worker** were taken over about 30 seconds after the kill, the
  length of a lease, and finished.
- **Two bugs showed up only under load** in 0.1.1 and are fixed, each with a test: a run
  [could stay leased to a worker that had stopped it](#a-run-could-stay-leased-to-a-worker-that-had-stopped-it),
  and a resumed run [could fail on the order of the keys in a JSON object](#a-resumed-run-could-fail-on-the-order-of-json-keys).

## Before and after

The same tests on 0.1.1 and on the code after it. Framework time per superstep at the
median and the 95th percentile, then runs per second and how busy the machine was:

<div class="hg-compare" markdown>

| Test | 0.1.1 | Now |
|---|---|---|
| Support, one at a time | 10 / 22 ms | 6 / 13 ms |
| Support, 100 open | 58 / 157 ms, 27.5 runs/s | 11 / 21 ms, 31.7 runs/s |
| Support, 500 open | 209 / 854 ms, 112.8 runs/s, 83% busy | 14 / 32 ms, 155.4 runs/s, 36% busy |
| Support, 5,000 open, 20-second model calls | 65 / 261 ms, 60% busy | 10 / 25 ms, 28% busy |
| Support, a burst of 5,000 | all done after 38 s | all done after 14 s |
| Lead assignment, 300 open | 604 / 3,511 ms, 36.1 runs/s, 98% busy | 202 / 948 ms, 60.9 runs/s, 95% busy |

</div>

What a run cost, with 500 support runs open and with the lead assignment:

<div class="hg-compare" markdown>

| | Support, 0.1.1 | Support, now | Lead assignment, 0.1.1 | Lead assignment, now |
|---|---|---|---|---|
| Database transactions per run | 59 | 11 | 226 | 74 |
| Worker CPU per run | 15.1 ms | 4.5 ms | 60.7 ms | 33.4 ms |
| Postgres CPU per run | 12.7 ms | 3.9 ms | 44.9 ms | 27.7 ms |

</div>

What changed:

- **The writes of many runs share a commit.** On Postgres, the journal writes,
  checkpoints and ends of runs that a worker's runs make at the same moment go to the
  database together: one statement each, in one transaction and one round trip. Each
  statement still checks its own run's lease.
- **Runs no longer move in step.** A worker took every queued run it had a slot for, so
  runs started together began in one worker and, with model calls that all took the same
  time, made their calls at the same moments, waiting for each other's work. Workers now
  look at the queue about every 50 ms, at moments that vary, and take at most 8 runs at a
  look.
- **Fewer round trips per write.** A write that runs alone is one statement, without
  `BEGIN`, `COMMIT` and the reset of the connection's session, which made four round
  trips of every write. A run's events about its own progress, `run.started`,
  `superstep.started` and `node.started`, go to the database with its next write.
- **Less Python per event.** The JSON schema of a model is built once per class, SQL
  texts are converted once, and JSON values that are already plain are not walked again.

## The set-up

| | |
|---|---|
| Machine | 4 virtual CPUs (Intel Xeon, 2.3 GHz), 15.7 GB of memory, Linux. |
| Database | Postgres 16 on the same machine, reached over TCP with TLS. `fsync` and `synchronous_commit` were on, but the file system was mounted without write barriers, so an fsync took about 50 µs. Changed from the defaults: `max_connections` 400, `shared_buffers` 2 GB, `effective_cache_size` 8 GB, `max_wal_size` 4 GB. |
| Workers | Four processes, each running `runtime.worker()` with 1,250 slots and a pool of 20 connections. Leases of 30 seconds, renewed every 10 seconds. Each worker looks at the queue about every 50 ms and takes at most 8 runs at a look, the defaults. |
| Models | Scripted. Each model call waits a set time, 1, 10 or 20 seconds, and returns a fixed answer. In two tests the time of each call varies at random between half and one and a half times that. No model API is called, so the tests measure Honeyguide and Postgres, not a provider. |
| Load | A separate process starts runs with `runtime.start()` across ten tenants. It keeps a number of runs open, starting a new one whenever one ends, or starts a burst of runs at once. The first seconds of each test are left out of the figures. |

There are two workloads.

**Support** (`scripts/loadtest/workloads.py`) is a workflow of three nodes. An agent with
one tool and a typed answer triages a ticket, with two model calls and one tool call; a
node asks the model for a reply; a step stores the reply. A run has 3 supersteps, 3 model
calls and 27 journal events, about 16 KB of journal.

**Lead assignment** is the [reference application](../examples/lead-assignment.md),
unchanged except that its scripted models wait before they answer. A run reads untrusted
text from a web form, routes its model calls between two models, hands off between two
agents, reads the tenant's routing rules from memory and assigns the lead with a governed
write to the simulated CRM through the action plane. A run has 4 supersteps, 3.5 model
calls and 57 journal events, about 46 KB of journal. The simulated CRM keeps its records
in the same database, so its work is part of the figures.

**Framework time per superstep** is the time from the start of one superstep to the start
of the next, minus the time the scripted models and tools waited. It is everything
Honeyguide does around the calls: journal writes, checkpoints, and waiting for a database
connection and for the worker's event loop. Only runs that executed in one attempt count.

## Results

<div class="hg-compare" markdown>

| Test | Runs open | Each model call | Runs completed | Runs per second | Run time, p50 / p95 | Framework time per superstep, p50 / p95 / p99 | Machine busy |
|---|---|---|---|---|---|---|---|
| Support, one at a time | 1 | 1 s | 20 | 0.3 | 3.08 / 3.10 s | 6 / 13 / 16 ms | 2% |
| Support | 100 | 1 s | 2,402 | 31.7 | 3.12 / 3.15 s | 11 / 21 / 26 ms | 8% |
| Support | 100 | 0.5 to 1.5 s | 2,441 | 31.9 | 3.06 / 3.88 s | 4 / 12 / 14 ms | 14% |
| Support | 500 | 1 s | 14,073 | 155.4 | 3.14 / 3.18 s | 14 / 32 / 43 ms | 36% |
| Support | 500 | 0.5 to 1.5 s | 14,365 | 157.4 | 3.11 / 3.94 s | 8 / 27 / 39 ms | 57% |
| Support | 1,000 | 1 s | 27,626 | 307.1 | 3.18 / 3.26 s | 22 / 65 / 95 ms | 63% |
| Support | 5,000 | 20 s | 16,613 | 83.0 | 60.12 / 60.18 s | 10 / 25 / 92 ms | 28% |
| Support, a burst | 5,000 started at once | 1 s | 5,000 | 364.3 | 6.83 / 9.02 s | 33 / 280 / 361 ms | 76% |
| Lead assignment | 300 | 1 s | 5,577 | 60.9 | 4.90 / 6.29 s | 202 / 948 / 1,339 ms | 95% |

</div>

A run's time includes waiting for the models: 3 seconds in the support workflow with
1-second calls, 60 seconds with 20-second calls, and about 3.5 seconds in the lead
assignment. In the burst, all 5,000 runs had completed 14 seconds after the first one was
started. A run waited 3.7 seconds in the queue at the median, because each worker takes
at most 8 runs at a look, and then moved on at 33 ms per step at the median. In 0.1.1 the
workers claimed every run within three seconds and then held more runs than the machine
could serve, so each run waited seconds for its turn at every step.

What the database and the workers did, as averages over each test:

<div class="hg-compare" markdown>

| Test | Transactions per second | Rows inserted per second | WAL per second | Postgres CPU, cores | Workers' CPU, cores | Largest worker |
|---|---|---|---|---|---|---|
| Support, 100 open | 422 | 872 | 1.2 MB | 0.1 | 0.2 | 55 MB |
| Support, 100 open, varying model times | 793 | 901 | 1.3 MB | 0.2 | 0.3 | 54 MB |
| Support, 500 open | 1,709 | 4,393 | 6.3 MB | 0.6 | 0.7 | 69 MB |
| Support, 500 open, varying model times | 3,155 | 4,435 | 6.1 MB | 0.8 | 1.3 | 66 MB |
| Support, 1,000 open | 3,067 | 8,586 | 12.8 MB | 1.0 | 1.3 | 78 MB |
| Support, 5,000 open | 1,029 | 2,319 | 4.0 MB | 0.4 | 0.6 | 123 MB |
| Support, a burst | 3,150 | 9,602 | 13.8 MB | 1.3 | 1.3 | 84 MB |
| Lead assignment, 300 open | 4,530 | 5,024 | 7.6 MB | 1.7 | 2.0 | 94 MB |

</div>

A support run made about 11 transactions with 500 runs open and a lead assignment run
about 74. When the model times varied, runs shared fewer commits: a support run then made
20 transactions with 500 runs open.

### Killed workers

In two tests, worker processes were killed with `SIGKILL` while they executed runs, and a
new worker was started five seconds after each kill.

<div class="hg-compare" markdown>

| Test | Killed | Runs the killed worker held | Taken over after, p50 / max | Outcome |
|---|---|---|---|---|
| Support, 2,000 open, 10-second model calls | Worker 0 after 70 s | 459 | 29.9 / 30.4 s | All 9,460 runs of the test completed, none twice. |
| | Worker 1 after 110 s | 458 | 30.8 / 31.3 s | |
| Lead assignment, 400 open, 10-second model calls | Worker 0 after 70 s | 111 | 31.6 / 31.7 s | All 1,497 runs of the test completed, none twice. 2,321 writes to the CRM, no lead written twice, none missing. |
| | Worker 2 after 100 s | 79 | 29.5 / 30.5 s | |

</div>

- A lease is renewed every 10 seconds for 30 seconds, so the runs of a dead worker are
  free again 20 to 30 seconds after it dies, and they are taken over at the next look for
  such runs. Each worker makes that look every 5 seconds or so, at moments that vary, so
  with three or four workers the first look comes soon: every run here was taken over
  29.5 to 31.7 seconds after the kill.
- A call that was in flight when its worker died was made again by the worker that took
  the run over, as the [guarantees](../architecture/guarantees.md) say. Nearly every run
  that a killed worker held had such a call, mostly a model call, since that is what a
  run waited on most of the time. The governed writes of the lead assignment were not
  sent twice: the action plane looks at its ledger and at the target before it sends a
  write again.
- The first worker that looked for the runs of a dead worker took them, 8 at a time, all
  within a second. In the lead assignment, one worker took all 111 runs of the first
  worker that was killed, and the worker started after that kill took 78 of the 79 runs
  of the second.

## Where the time goes

These figures come from `pg_stat_statements`, from the CPU time of each process, from the
times in the journal, and from profiles of the workers taken with cProfile and py-spy.

- **One run at a time,** a superstep took 6 ms at the median, and how long depended on
  what it did: the superstep that stores the reply, with one step call, took 1.6 ms; the
  one that asks the model for the reply took 5.5 ms; the agent's superstep, with two
  model calls and a tool call, took 12 ms, which sets the 95th percentile. Every call
  writes `call.started` before it runs and `call.completed` after it, so that a crash in
  between is noticed, and each of those writes is a round trip of about 0.25 ms here.
  Most of the rest is Python: building, checking and encoding each event, and the agent's
  own work on each answer.
- **Under load, runs share their writes, and wait for each other's work.** A worker runs
  all its runs on one event loop, so the Python work of a run waits behind that of the
  runs that are due at the same moment. With 100 runs open, the time per step was 11 ms
  at the median when every model call took one second, and 4 ms when the times varied,
  because runs that keep in step are due together. Runs that keep in step share more
  commits, though: a run made 13 transactions when the times were the same and 25 when
  they varied.
- **Where a worker's CPU goes.** Profiles of the workers put about half of it in
  Honeyguide's own Python for each event and each call (checking values with pydantic,
  encoding JSON in its canonical form, removing secrets) and about a third in the
  database driver, TLS and the kernel's socket calls. TLS alone took about 12%.
- **Looking for the runs of dead workers reads every running run.** With 5,000 runs
  executing, such a look took 64 ms on average, against 0.07 ms for a look at the queue
  alone, so a worker makes it only every 5 seconds or so, at moments that vary. In 0.1.1
  every look at the queue counted the executing runs, twice a second per worker.
- **A heartbeat renews all of a worker's leases in one statement.** With 1,250 runs per
  worker it took 18 ms on average, every 10 seconds per worker.
- **In the lead assignment, the action plane takes the largest share.** A third of a
  worker's time went to governed writes. Each one moves through the stages of the ledger,
  proposed, ready, reserved, executing, written and succeeded, with database writes at
  each stage: about 30 statements per governed write, besides those of the simulated CRM.
  While a write counts the tenant's recent writes against the caps of its action, it
  holds an advisory lock for the tenant, so the writes of one tenant follow one another.
  Waiting for that lock took 2.8 ms on average, and the two counts took 1.3 and 1.1 ms.
  The counts read every write of the tenant in the last hour, so they take longer as a
  tenant writes more.

## What this means for a deployment

*Recommendations*, from these tests:

- Give Postgres a host of its own. In these tests it needed nearly as much CPU as the
  workers together.
- Plan for runs per second rather than runs open. A run that waits for a model holds a
  slot and little else: 5,000 executing runs kept this machine 28% busy when each model
  call took 20 seconds. Work out the database's load from the runs per second: about 11
  transactions per run of a small agent workflow here, and about 74 per run of the lead
  assignment.
- Many slots per worker are fine for runs that mostly wait for models. Workers with 1,250
  slots used at most 123 MB of memory. Size the slots, the connection pool and the
  database's `max_connections` together ([Connections](database.md#connecting)).
- Leave each worker room for the runs of a worker that dies, since the first worker that
  looks for them can take them all.
- With many workers, consider a longer `--poll-interval`. Each worker looks at the queue
  about 20 times a second: with one run at a time, four workers kept 2% of a core of
  Postgres busy, mostly with those looks, and 100 workers would look 25 times as often.
- Lower `lease_seconds` if 20 to 35 seconds is too long to wait before the runs of a dead
  worker continue. Heartbeats then have to come more often.

## Two bugs the tests found

Both were found in the load tests of 0.1.1 and fixed in it.

### A run could stay leased to a worker that had stopped it

With 5,000 runs open, 53 of 16,407 runs stayed `running` and never finished. A worker had
claimed them while its heartbeat statement was in flight. The answer to the heartbeat did
not list them yet, so the worker took them for lost and stopped executing them, but its
later heartbeats kept renewing their leases, so no other worker could take them over. Now
a heartbeat only judges the runs that the worker held when the heartbeat was sent, and a
worker hands back every run it stops. Handing back is fenced by the lease, so it changes
nothing when another worker owns the run. The tests are in
`packages/honeyguide-runtime/tests/test_worker.py`. With the fix, all 16,468 runs of the
same test completed.

### A resumed run could fail on the order of JSON keys

In the first test with killed workers, 191 runs failed with `NonDeterminismError` after
they were taken over. Postgres keeps the journal and the state as `jsonb`, which does not
keep the order of the keys in an object. A node that built a string from a dict in its
state, here `json.dumps(state.triage)` in a model request, built a different string after
the resume, so its model call no longer matched the journal. Now the runtime hands state
and call results to node code with the keys of every dict sorted, the first time a node
runs and after a resume. The test is
`test_a_resumed_node_sees_dicts_with_their_keys_in_the_same_order` in
`packages/honeyguide-runtime/tests/test_durability.py`. With the fix, all 8,902 runs of
the same test completed.

## Limits of these tests

- One machine. Postgres, four workers and the load generator shared four cores, and the
  workers reached Postgres without a network in between. Over a network every round trip
  takes longer, so each write does too, although the database does no more work. Shared
  commits then save more.
- A file system without write barriers, where an fsync took about 50 µs. With
  `synchronous_commit` on, every commit waits for an fsync, and a disk that really
  flushes its cache takes longer.
- Scripted models. In most tests every call takes the same time, which keeps runs that
  start together in step; two tests vary the times. Nothing tested rate limits, errors,
  retries or streaming from a provider.
- Short tests, 60 to 200 seconds each after a warm-up, on empty tables. Hours of load,
  with the journal growing (nothing prunes it yet) and autovacuum at work, were not
  tested.
- Only workers were killed. Postgres was not restarted, failed over or cut off.
- SQLite was not load-tested. It is meant for one process.

## Run them yourself

You need the repository with its development dependencies (`uv sync --all-groups`) and a
Postgres database you can spare: the test needs a superuser or the owner of its schema,
and it resets `pg_stat_statements`. Then, for example:

```bash
export HONEYGUIDE_DATABASE_URL=postgresql://honeyguide:honeyguide@127.0.0.1:5432/honeyguide
uv run python scripts/loadtest/run.py --workload support --inflight 500 --duration 90
```

The test drops and creates the schema `loadtest`, starts the workers, keeps the runs open
for `--duration` seconds, waits for the open runs to end and prints a summary with the
figures used on this page. It also writes them, with one sample per second, to a JSON
file in `scripts/loadtest/out/`. When Postgres loads the extension `pg_stat_statements`,
the summary also lists the statements that took the most time.

| Option | Default | Meaning |
|---|---|---|
| `--workload` | `support` | `support`, or `leads` for the reference application |
| `--workers` | 4 | Worker processes |
| `--concurrency` | 1250 | Slots per worker |
| `--pool` | 20 | Database connections per worker |
| `--poll-interval` | 0.05 | Seconds between two looks at the queue, on average |
| `--claim-batch` | 8 | Most runs a worker takes at one look |
| `--model-latency` | 1 | Seconds each model call takes |
| `--model-jitter` | 0 | For `support`: vary the time of each call by up to this share either way, such as 0.5 for 50% |
| `--inflight` | 1000 | Runs to keep open |
| `--ramp` | 0 | Seconds over which to reach `--inflight` |
| `--burst` | 0 | Start this many runs at once instead |
| `--duration` | 120 | Seconds to keep starting runs |
| `--warmup` | 20 | Seconds left out of the figures |
| `--kill` | | Kill a worker with `SIGKILL`, such as `0@60` for worker 0 after 60 seconds. May be given more than once. |
| `--restart` | | Start a new worker five seconds after each kill |
| `--schema` | `loadtest` | The schema that is dropped and created again |

`scripts/loadtest/README.md` has the command for each test on this page, and
`scripts/loadtest/results/` the summary that each one printed, with those of 0.1.1.
