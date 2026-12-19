# Load tests

Many runs at once on several worker processes and one Postgres database, with scripted
models that take a set time to answer. The results and what they mean are on the
[Load tests](../../docs/deployment/load-tests.md) page of the documentation.

| File | What it is |
|---|---|
| `run.py` | The load generator. It prepares the schema, starts the workers, starts runs, kills workers when asked, samples the machine and the database once a second, and writes the results. |
| `worker.py` | One worker process, started by `run.py`. |
| `workloads.py` | The support workflow and its scripted model, and the leads given to the reference application. |
| `results/` | The summary each test on the documentation page printed, and its figures as JSON (without the samples per second). The files named `0.1.1-` are the same tests on version 0.1.1, before the work on the time per step, and those named `before-fix-` come from the two tests that found the bugs in 0.1.1, before they were fixed. |

## Before you start

- A Postgres database you can spare. `run.py` drops and creates the schema `loadtest`
  (`--schema`), so it needs a superuser or the owner of that schema, and it resets
  `pg_stat_statements` when that extension is installed.
- The `leads` workload needs the `vector` extension, which `run.py` creates in the schema
  `public` when it can.
- The development dependencies: `uv sync --all-groups`.
- For thousands of runs, more connections than the default 100. The tests on the
  documentation page ran with these settings, followed by a restart of Postgres:

```sql
ALTER SYSTEM SET max_connections = 400;
ALTER SYSTEM SET shared_buffers = '2GB';
ALTER SYSTEM SET effective_cache_size = '8GB';
ALTER SYSTEM SET max_wal_size = '4GB';
ALTER SYSTEM SET shared_preload_libraries = 'pg_stat_statements';
ALTER SYSTEM SET track_io_timing = on;
```

## The tests on the documentation page

Each command was run with `HONEYGUIDE_DATABASE_URL` set, from the root of the
repository. `uv run python scripts/loadtest/run.py --help` lists every option.

```bash
LT="uv run python scripts/loadtest/run.py"

# Support workflow, one run at a time, 1-second model calls
$LT --workload support --inflight 1 --duration 60 --warmup 10
# 100, 500 and 1,000 runs open
$LT --workload support --inflight 100 --duration 75 --warmup 15
$LT --workload support --inflight 500 --duration 90 --warmup 20
$LT --workload support --inflight 1000 --duration 90 --warmup 20
# The same with model calls that take between 0.5 and 1.5 seconds
$LT --workload support --inflight 100 --duration 75 --warmup 15 --model-jitter 0.5
$LT --workload support --inflight 500 --duration 90 --warmup 20 --model-jitter 0.5
# 5,000 runs open, reached over 60 seconds, 20-second model calls
$LT --workload support --inflight 5000 --ramp 60 --duration 200 --warmup 100 --model-latency 20 --drain-timeout 180
# A burst of 5,000 runs started at once
$LT --workload support --burst 5000 --warmup 0
# The reference application, 300 runs open
$LT --workload leads --inflight 300 --duration 90 --warmup 20 --leads 12000
# Workers killed with SIGKILL and replaced five seconds later
$LT --workload support --inflight 2000 --ramp 30 --duration 160 --warmup 50 --model-latency 10 \
    --kill 0@70 --kill 1@110 --restart --drain-timeout 240
$LT --workload leads --inflight 400 --ramp 30 --duration 150 --warmup 45 --model-latency 10 --leads 4000 \
    --kill 0@70 --kill 2@100 --restart --drain-timeout 240
```

Each test prints a summary and writes it, with the figures and one sample per second, to
`scripts/loadtest/out/` (`--out` names the file). The workers' logs and their samples
are in the same folder.

The workers look at the queue and claim runs as `honeyguide worker` does by default:
about every 50 ms, at most 8 runs at a time. `--poll-interval` and `--claim-batch`
change both. `--poll-interval 0.5 --claim-batch 1250` comes close to how version 0.1.1
claimed runs: every free slot, about every half second.
