# Load tests

This page gives the results of Honeyguide's load tests: how many runs one Postgres
database and four workers carried, how much time the framework added to each step, and
what happened to the runs when workers were killed under load. The tests ran on one
machine with four CPU cores, which Postgres, the workers and the load generator shared.
The numbers show where the limits of such a machine are and how Honeyguide behaves at
them. They are not a forecast for a production deployment, where Postgres has a host of
its own. The harness is in `scripts/loadtest/`, so the tests can be run again on other
hardware: see [Run them yourself](#run-them-yourself).

## What the tests found

- **No run was lost or finished twice.** All 47,462 runs of the eight tests below
  completed, including the runs whose workers were killed with `SIGKILL` while they
  executed. In the reference application, no lead got its CRM write twice and none went
  without it.
- **5,000 runs executed at the same time** on four workers and one database, with model
  calls that took 20 seconds each. On average 4,972 runs were executing, and the
  machine was 60% busy.
- **About 110 to 130 runs a second** was the most this machine carried for a workflow of
  three model calls, and about 36 a second for the reference application, which
  uses all five areas in every run. Postgres and the workers then used about the same
  share of the four cores, and the cores were nearly all busy.
- **The framework's time per step** was 10 ms at the median with one run at a time.
  Under load it rose to between 58 and 209 ms at the median and to between 0.16 and 0.85
  seconds at the 95th percentile, even when most of the machine was idle. Most of the
  rise comes from runs that start together and stay in step, so that their database
  calls queue in one worker at the same moments: see
  [Where the time goes](#where-the-time-goes). The design target, under 10 ms per step at
  the 95th percentile, is not met.
- **The runs of a killed worker** were taken over about 30 seconds after the kill, the
  length of a lease, and finished.
- **Two bugs showed up only under load** and are fixed, each with a test: a run
  [could stay leased to a worker that had stopped it](#a-run-could-stay-leased-to-a-worker-that-had-stopped-it),
  and a resumed run [could fail on the order of the keys in a JSON object](#a-resumed-run-could-fail-on-the-order-of-json-keys).

## The set-up

| | |
|---|---|
| Machine | 4 virtual CPUs (Intel Xeon, 2.3 GHz), 15.7 GB of memory, Linux. |
| Database | Postgres 16 on the same machine, reached over TCP with TLS. `fsync` and `synchronous_commit` were on, but the file system was mounted without write barriers, so an fsync took about 50 µs. Changed from the defaults: `max_connections` 400, `shared_buffers` 2 GB, `effective_cache_size` 8 GB, `max_wal_size` 4 GB. |
| Workers | Four processes, each running `runtime.worker()` with 1,250 slots and a pool of 20 connections. Leases of 30 seconds, renewed every 10 seconds. Each worker looks at the queue every half second. |
| Models | Scripted. Each model call waits a fixed time, 1, 10 or 20 seconds, and returns a fixed answer. No model API is called, so the tests measure Honeyguide and Postgres, not a provider. |
| Load | A separate process starts runs with `runtime.start()` across ten tenants. It keeps a number of runs open, starting a new one whenever one ends, or starts a burst of runs at once. The first seconds of each test are left out of the figures. |

There are two workloads.

**Support** (`scripts/loadtest/workloads.py`) is a workflow of three nodes. An agent with
one tool and a typed answer triages a ticket, with two model calls and one tool call; a
node asks the model for a reply; a step stores the reply. A run has 3 supersteps, 3
model calls and 27 journal events, about 16 KB of journal.

**Lead assignment** is the [reference application](../examples/lead-assignment.md),
unchanged except that its scripted models wait before they answer. A run reads
untrusted text from a web form, routes its model calls between two models, hands off
between two agents, reads the tenant's routing rules from memory and assigns the lead
with a governed write to the simulated CRM through the action plane. A run has 4
supersteps, 3.6 model calls and 57 journal events, about 46 KB of journal. The simulated
CRM keeps its records in the same database, so its work is part of the figures.

**Framework time per superstep** is the time from the start of one superstep to the
start of the next, minus the time the scripted models and tools waited. It is
everything Honeyguide does around the calls: journal writes, checkpoints, and waiting
for a database connection and for the worker's event loop. Only runs that executed in
one attempt count.

## Results

<div class="hg-compare" markdown>

| Test | Runs open | Each model call | Runs completed | Runs per second | Run time, p50 / p95 | Framework time per superstep, p50 / p95 / p99 | Machine busy |
|---|---|---|---|---|---|---|---|
| Support, one at a time | 1 | 1 s | 18 | 0.3 | 3.48 / 3.51 s | 10 / 22 / 24 ms | 2% |
| Support | 100 | 1 s | 2,151 | 27.5 | 3.48 / 3.73 s | 58 / 157 / 208 ms | 19% |
| Support | 500 | 1 s | 10,430 | 112.8 | 4.08 / 5.86 s | 209 / 854 / 1,331 ms | 83% |
| Support | 5,000 | 20 s | 16,468 | 82.1 | 60.69 / 61.05 s | 65 / 261 / 419 ms | 60% |
| Support, a burst | 5,000 started at once | 1 s | 5,000 | 130.7 | 27.84 / 33.18 s | 6.1 / 15.2 / 19.3 s | 95% |
| Lead assignment | 300 | 1 s | 3,055 | 36.1 | 7.66 / 13.09 s | 604 / 3,511 / 4,462 ms | 98% |

</div>

A run's time includes waiting for the models: 3 seconds in the support workflow with
1-second calls, 60 seconds with 20-second calls, and 3.5 seconds in the lead assignment.
In the burst, all 5,000 runs had completed 38 seconds after the first one was started.
The workers claimed each run within three seconds of its start, but then held more runs
than the machine could serve, so each run waited seconds for its turn at every step.

What the database and the workers did, as averages over each test:

<div class="hg-compare" markdown>

| Test | Transactions per second | Rows inserted per second | WAL per second | Postgres CPU, cores | Workers' CPU, cores | Largest worker |
|---|---|---|---|---|---|---|
| Support, 100 open | 1,706 | 801 | 1.2 MB | 0.3 | 0.4 | 61 MB |
| Support, 500 open | 6,600 | 3,167 | 5.0 MB | 1.4 | 1.7 | 80 MB |
| Support, 5,000 open | 4,804 | 2,299 | 4.0 MB | 1.0 | 1.3 | 136 MB |
| Support, a burst | 7,524 | 3,618 | 5.6 MB | 1.5 | 2.1 | 114 MB |
| Lead assignment, 300 open | 8,160 | 2,948 | 4.5 MB | 1.6 | 2.2 | 117 MB |

</div>

A support run made about 58 transactions and a lead assignment run about 225.

### Killed workers

In two tests, worker processes were killed with `SIGKILL` while they executed runs, and
a new worker was started five seconds after each kill.

<div class="hg-compare" markdown>

| Test | Killed | Runs the killed worker held | Taken over after, p50 / max | Outcome |
|---|---|---|---|---|
| Support, 2,000 open, 10-second model calls | Worker 0 after 70 s | 581 | 29.4 / 30.5 s | All 8,902 runs of the test completed, none twice. |
| | Worker 1 after 110 s | 701 | 29.5 / 31.7 s | |
| Lead assignment, 400 open, 10-second model calls | Worker 0 after 70 s | 67 | 29.3 / 30.2 s | All 1,438 runs of the test completed, none twice. 2,229 writes to the CRM, no lead written twice, none missing. |
| | Worker 2 after 100 s | 174 | 29.2 / 29.8 s | |

</div>

- A lease is renewed every 10 seconds for 30 seconds, so the runs of a dead worker are
  taken over 20 to 30 seconds after it dies, and at the next look at the queue. Here the
  kills came just after a heartbeat, close to the longest case.
- A call that was in flight when its worker died was made again by the worker that took
  the run over, as the [guarantees](../architecture/guarantees.md) say. Nearly every run
  that a killed worker held had such a call, mostly a model call, since that is what a
  run waited on most of the time. The governed writes of the lead assignment were not sent
  twice: the action plane looks at its ledger and at the target before it sends a write
  again.
- One worker took most of a dead worker's runs at once, because a worker claims as many
  runs as it has free slots. In both tests the second kill hit the worker that had taken
  most of the first worker's runs, so those runs were taken over twice. They completed
  about 80 seconds after the first kill at the median.

## Where the time goes

These figures come from `pg_stat_statements`, from the CPU time of each process, from
the times in the journal, and from probes that timed database calls on their own.

- **With one run at a time,** a superstep took 10 ms at the median: about 1 ms for each of
  its nine or so journal events, most of it spent in the database layer. Honeyguide runs
  each statement in a transaction of its own, so a journal write takes four or five round
  trips: `BEGIN`, the statement, `COMMIT`, and the `RESET ALL` that the connection pool
  sends when the connection goes back. `SELECT 1` through the database layer took 0.46 ms
  at the median, against 0.12 ms on a bare asyncpg connection. Postgres itself spent
  less than 0.1 ms on each statement of a run.
- **Runs that start together stay in step.** When a worker looks at the queue, it claims
  every queued run it has a free slot for, so the runs started in the same half second
  begin together, in one worker. The scripted models all take exactly the same time, so
  those runs then make their calls at the same moments: with 100 runs open, they started
  in groups of 25 to 100 within 50 ms of each other. Their database calls reach the
  worker's event loop together and wait for each other. Inside one worker, a database
  call took 0.8 ms at the median with one run executing and 7 to 8 ms with 25 runs in
  step. Running the same 100 runs on 16 workers instead of 4 did not change the time per
  step, because each group still landed in one worker. Models whose answers take more or
  less time would spread the runs out more than these tests did.
- **Postgres and the workers need about the same CPU.** With 500 runs open, Postgres
  used 1.4 cores and the four workers 1.7 cores together. On a machine where both share
  four cores, they run out together.
- **Claiming gets slower as more runs execute.** To keep tenants fair, the query that
  claims runs counts how many runs each tenant has executing. With 5,000 runs executing
  it took 10 ms on average, and each worker runs it every half second.
- **A heartbeat renews all of a worker's leases in one statement.** With 1,250 runs per
  worker it took 18 ms on average, every 10 seconds per worker.
- **A governed write takes a lock per tenant.** The action plane takes an advisory lock
  for the tenant while it counts the tenant's recent writes against the caps of the
  action and records the write, so the writes of one tenant follow one another. In the
  lead assignment, taking an advisory lock took 1 ms on average, and each of the two
  counts behind the caps 0.6 to 0.7 ms.

## What this means for a deployment

*Recommendations*, from these tests:

- Give Postgres a host of its own. In these tests it needed about as much CPU as all the
  workers together.
- Plan for runs per second rather than runs open. A run that waits for a model holds a
  slot and little else: 5,000 executing runs kept this machine 60% busy when each model
  call took 20 seconds, and 500 runs kept it 83% busy when each call took one second.
  Work out the database's load from the runs per second: about 58 transactions per run
  of a small agent workflow here, and about 225 per run of the lead assignment.
- Many slots per worker are fine for runs that mostly wait for models. Workers with
  1,250 slots used at most 136 MB of memory, and their event loops lagged by 1 to 9 ms at
  the median. Size the slots, the connection pool and the database's
  `max_connections` together ([Connections](database.md#connecting)).
- Leave each worker room for the runs of a worker that dies, since one worker can take
  them all at once.
- Lower `lease_seconds` if 20 to 30 seconds is too long to wait before the runs of a dead
  worker continue. Heartbeats then have to come more often.

## Two bugs the tests found

### A run could stay leased to a worker that had stopped it

With 5,000 runs open, 53 of 16,407 runs stayed `running` and never finished. A worker had
claimed them while its heartbeat statement was in flight. The answer to the heartbeat did
not list them yet, so the worker took them for lost and stopped executing them, but its
later heartbeats kept renewing their leases, so no other worker could take them over.
Now a heartbeat only judges the runs that the worker held when the heartbeat was sent,
and a worker hands back every run it stops. Handing back is fenced by the lease, so it
changes nothing when another worker owns the run. The tests are in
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
  takes longer, so each journal write does too, although the database does no more work.
- A file system without write barriers, where an fsync took about 50 µs. With
  `synchronous_commit` on, every commit waits for an fsync, and a disk that really
  flushes its cache takes longer.
- Scripted models that always take the same time, which keeps runs that start together
  in step. Nothing tested rate limits, errors, retries or streaming from a provider.
- Short tests, 75 to 200 seconds each after a warm-up, on empty tables. Hours of load,
  with the journal growing (nothing prunes it yet) and autovacuum at work, were not
  tested.
- Only workers were killed. Postgres was not restarted, failed over or cut off.
- SQLite was not load-tested. It is meant for one process.

## Run them yourself

You need the repository with its development dependencies (`uv sync --all-groups`) and
a Postgres database you can spare: the test needs a superuser or the owner of its schema,
and it resets `pg_stat_statements`. Then, for example:

```bash
export HONEYGUIDE_DATABASE_URL=postgresql://honeyguide:honeyguide@127.0.0.1:5432/honeyguide
uv run python scripts/loadtest/run.py --workload support --inflight 500 --duration 90
```

The test drops and creates the schema `loadtest`, starts the workers, keeps the runs
open for `--duration` seconds, waits for the open runs to end and prints a summary with
the figures used on this page. It also writes them, with one sample per second, to a JSON
file in `scripts/loadtest/out/`. When Postgres loads the extension `pg_stat_statements`,
the summary also lists the statements that took the most time.

| Option | Default | Meaning |
|---|---|---|
| `--workload` | `support` | `support`, or `leads` for the reference application |
| `--workers` | 4 | Worker processes |
| `--concurrency` | 1250 | Slots per worker |
| `--pool` | 20 | Database connections per worker |
| `--model-latency` | 1 | Seconds each model call takes |
| `--inflight` | 1000 | Runs to keep open |
| `--ramp` | 0 | Seconds over which to reach `--inflight` |
| `--burst` | 0 | Start this many runs at once instead |
| `--duration` | 120 | Seconds to keep starting runs |
| `--warmup` | 20 | Seconds left out of the figures |
| `--kill` | | Kill a worker with `SIGKILL`, such as `0@60` for worker 0 after 60 seconds. May be given more than once. |
| `--restart` | | Start a new worker five seconds after each kill |
| `--schema` | `loadtest` | The schema that is dropped and created again |

`scripts/loadtest/README.md` has the command for each test on this page, and
`scripts/loadtest/results/` the summary that each one printed.
