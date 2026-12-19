"""Load test: many concurrent runs on several worker processes and one Postgres database.

::

    uv run python scripts/loadtest/run.py --workload support --workers 4 --inflight 2000 --duration 120

The script

1. drops and recreates one schema (``loadtest`` by default) and creates the tables there,
2. starts ``--workers`` worker processes (``worker.py``),
3. keeps ``--inflight`` runs open for ``--duration`` seconds: whenever runs end, it starts
   new ones (or, with ``--burst N``, starts N runs at once and waits for them),
4. kills workers with SIGKILL when ``--kill`` says so, and can start a replacement,
5. samples once a second: runs by status, CPU of the workers and of Postgres, the
   database's transactions and WAL,
6. waits until every run has ended, stops the workers, and reads the results from the
   database: throughput, latency percentiles, the framework's time per superstep,
   recovery of the runs a killed worker held, duplicates, and the statements that cost
   Postgres the most time.

The results go to a JSON file and a Markdown summary. Only point it at a database you
can spare: it needs a superuser or the owner of the schema, and it resets
``pg_stat_statements`` when that extension is installed.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import os
import platform
import signal
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from workloads import SUPPORT, TOOL_LATENCY, lead_fields, lead_id, support_graph, support_input

from honeyguide.core import Scope
from honeyguide.core.db.postgres import PostgresDatabase
from honeyguide.runtime import Runtime

HERE = Path(__file__).resolve().parent
DEFAULT_DSN = "postgresql://honeyguide:honeyguide@127.0.0.1:5432/honeyguide"
OPEN = ("queued", "running", "waiting")
TICK = os.sysconf("SC_CLK_TCK") if hasattr(os, "sysconf") else 100


# -- CPU, from /proc (Linux) ---------------------------------------------------------------------


def _ticks(pid: int) -> int | None:
    try:
        fields = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()
    except (OSError, IndexError):
        return None
    return int(fields[11]) + int(fields[12])


def _postgres_pids() -> list[int]:
    pids = []
    for entry in Path("/proc").iterdir():
        if entry.name.isdigit():
            with contextlib.suppress(OSError):
                if (entry / "comm").read_text().strip() == "postgres":
                    pids.append(int(entry.name))
    return pids


def _machine() -> tuple[int, int]:
    """Busy and total jiffies of all CPUs."""
    try:
        values = [int(v) for v in Path("/proc/stat").read_text().splitlines()[0].split()[1:]]
    except OSError:
        return 0, 0
    idle = values[3] + (values[4] if len(values) > 4 else 0)
    total = sum(values[:8])
    return total - idle, total


class CpuMeter:
    """CPU used by groups of processes between two samples, as a share of one core."""

    def __init__(self) -> None:
        self.last: dict[int, int] = {}
        self.last_machine = _machine()
        self.last_time = time.monotonic()

    def sample(self, groups: dict[str, list[int]]) -> dict[str, float]:
        now = time.monotonic()
        elapsed = max(1e-6, now - self.last_time)
        current: dict[int, int] = {}
        result: dict[str, float] = {}
        for name, pids in groups.items():
            used = 0
            for pid in pids:
                ticks = _ticks(pid)
                if ticks is None:
                    continue
                current[pid] = ticks
                used += ticks - self.last.get(pid, ticks)
            result[name] = round(100.0 * used / TICK / elapsed, 1)
        busy, total = _machine()
        last_busy, last_total = self.last_machine
        result["machine"] = round(100.0 * (busy - last_busy) / max(1, total - last_total), 1)
        self.last, self.last_machine, self.last_time = current, (busy, total), now
        return result


# -- the test ------------------------------------------------------------------------------------


@dataclass
class WorkerProcess:
    index: int
    process: subprocess.Popen[bytes]
    stats: Path
    started: float
    killed_at: float | None = None

    def last_stats(self) -> dict[str, Any] | None:
        with contextlib.suppress(OSError, ValueError, IndexError):
            lines = self.stats.read_text().splitlines()
            return json.loads(lines[-1]) if lines else None
        return None


@dataclass
class Test:
    options: argparse.Namespace
    db: PostgresDatabase
    runtime: Runtime
    tenants: list[str]
    workdir: Path
    workers: list[WorkerProcess] = field(default_factory=list)
    samples: list[dict[str, Any]] = field(default_factory=list)
    kills: list[dict[str, Any]] = field(default_factory=list)
    submitted: int = 0
    submit_errors: int = 0
    t0: float = 0.0
    submit_end: float = 0.0
    next_worker: int = 0
    top_statements: list[dict[str, Any]] | str = field(default_factory=list)

    # -- workers --------------------------------------------------------------------------

    def start_worker(self) -> WorkerProcess:
        index = self.next_worker
        self.next_worker += 1
        stats = self.workdir / f"worker-{index}.jsonl"
        o = self.options
        command = [
            sys.executable,
            str(HERE / "worker.py"),
            "--dsn", o.dsn, "--schema", o.schema, "--workload", o.workload,
            "--concurrency", str(o.concurrency), "--pool", str(o.pool),
            "--poll-interval", str(o.poll_interval), "--claim-batch", str(o.claim_batch),
            "--model-latency", str(o.model_latency), "--model-jitter", str(o.model_jitter),
            "--lease-seconds", str(o.lease_seconds), "--heartbeat-seconds", str(o.heartbeat_seconds),
            "--stats", str(stats),
        ]  # fmt: skip
        log = (self.workdir / f"worker-{index}.log").open("wb")
        process = subprocess.Popen(command, stdout=log, stderr=subprocess.STDOUT)
        worker = WorkerProcess(index=index, process=process, stats=stats, started=time.time())
        self.workers.append(worker)
        return worker

    async def wait_ready(self, workers: list[WorkerProcess], timeout: float = 60.0) -> None:
        deadline = time.monotonic() + timeout
        while any(w.last_stats() is None for w in workers):
            for w in workers:
                if w.process.poll() is not None:
                    raise SystemExit(
                        f"worker {w.index} exited early; see {self.workdir}/worker-{w.index}.log"
                    )
            if time.monotonic() > deadline:
                raise SystemExit("workers did not report within a minute")
            await asyncio.sleep(0.2)

    async def kill(self, index: int) -> None:
        worker = next(w for w in self.workers if w.index == index)
        stats = worker.last_stats() or {}
        worker.process.send_signal(signal.SIGKILL)
        worker.process.wait()
        killed_at = time.time()
        worker.killed_at = killed_at
        owner = stats.get("owner")
        rows = await self.db.fetch_all(
            "SELECT run_id FROM hg_runs WHERE lease_owner = :owner AND status = 'running'", {"owner": owner}
        )
        held = [row["run_id"] for row in rows]
        print(f"  t={killed_at - self.t0:6.1f}s  killed worker {index} (SIGKILL); it held {len(held)} runs")
        self.kills.append({"worker": index, "owner": owner, "at": killed_at, "held": held})
        if self.options.restart:
            await asyncio.sleep(self.options.restart_delay)
            replacement = self.start_worker()
            print(f"  t={time.time() - self.t0:6.1f}s  started worker {replacement.index} in its place")

    def stop_workers(self) -> None:
        for worker in self.workers:
            if worker.process.poll() is None:
                worker.process.send_signal(signal.SIGTERM)
        for worker in self.workers:
            try:
                worker.process.wait(timeout=60)
            except subprocess.TimeoutExpired:
                worker.process.kill()

    # -- load -----------------------------------------------------------------------------

    def run_input(self, index: int) -> tuple[str, dict[str, Any], Scope]:
        tenant = self.tenants[index % len(self.tenants)]
        if self.options.workload == "support":
            return SUPPORT, support_input(index), Scope.system(tenant)
        return "lead-assignment", {"lead_id": lead_id(index)}, Scope.system(tenant, "lead-router")

    async def start_runs(self, count: int) -> None:
        semaphore = asyncio.Semaphore(32)

        async def one(index: int) -> None:
            workflow, payload, scope = self.run_input(index)
            async with semaphore:
                try:
                    await self.runtime.start(workflow, payload, scope=scope)
                except Exception as exc:
                    self.submit_errors += 1
                    if self.submit_errors <= 5:
                        print(f"  could not start a run: {exc!r}")

        first = self.submitted
        if self.options.workload == "leads":
            count = max(0, min(count, self.options.leads - first))
        self.submitted += count
        await asyncio.gather(*(one(index) for index in range(first, first + count)))

    async def open_runs(self) -> int:
        return int(
            await self.db.fetch_val(
                "SELECT count(*) FROM hg_runs WHERE status IN ('queued', 'running', 'waiting')"
            )
        )

    async def keep_inflight(self, stop_at: float) -> None:
        ramp = self.options.ramp
        while time.time() < stop_at:
            target = self.options.inflight
            if ramp > 0:
                target = round(target * min(1.0, (time.time() - self.t0) / ramp))
            missing = target - await self.open_runs()
            if missing > 0:
                await self.start_runs(min(missing, self.options.max_start_batch))
                if self.options.workload == "leads" and self.submitted >= self.options.leads:
                    print("  every seeded lead has a run; no more runs are started")
                    return
            await asyncio.sleep(0.1)

    # -- sampling -------------------------------------------------------------------------

    async def sample_forever(self) -> None:
        meter = CpuMeter()
        generator = os.getpid()
        previous_db: dict[str, Any] | None = None
        while True:
            await asyncio.sleep(1.0)
            with contextlib.suppress(Exception):
                await self._sample(meter, generator, previous_db)
                previous_db = self.samples[-1]["db_raw"] if self.samples else None

    async def _sample(self, meter: CpuMeter, generator: int, previous: dict[str, Any] | None) -> None:
        now = time.time()
        live = [w for w in self.workers if w.process.poll() is None]
        groups = {f"worker-{w.index}": [w.process.pid] for w in live}
        groups["postgres"] = _postgres_pids()
        groups["load-generator"] = [generator]
        cpu = meter.sample(groups)
        status = {
            row["status"]: int(row["n"])
            for row in await self.db.fetch_all(
                "SELECT status, count(*) AS n FROM hg_runs WHERE status IN ('queued', 'running', 'waiting') "
                "GROUP BY status"
            )
        }
        raw = await self.db.fetch_one(
            "SELECT xact_commit + xact_rollback AS xacts, tup_inserted, tup_updated, tup_fetched, "
            "pg_wal_lsn_diff(pg_current_wal_lsn(), '0/0') AS wal "
            "FROM pg_stat_database WHERE datname = current_database()"
        )
        connections = await self.db.fetch_one(
            "SELECT count(*) AS total, count(*) FILTER (WHERE state = 'active') AS active "
            "FROM pg_stat_activity WHERE datname = current_database()"
        )
        assert raw is not None
        assert connections is not None
        raw = {key: float(value) for key, value in raw.items()}
        rates: dict[str, float] = {}
        if previous is not None:
            seconds = max(1e-6, now - previous["t"])
            for key in ("xacts", "tup_inserted", "tup_updated", "tup_fetched", "wal"):
                rates[key + "_per_s"] = round((raw[key] - previous[key]) / seconds, 1)
        raw["t"] = now
        workers = {}
        for w in live:
            stats = w.last_stats()
            if stats is not None:
                workers[w.index] = {
                    key: stats[key]
                    for key in ("executed", "active", "model_calls", "model_in_flight", "loop_lag_p50_ms",
                                "loop_lag_max_ms", "rss_mb")
                }  # fmt: skip
        self.samples.append(
            {
                "t": round(now - self.t0, 2),
                "runs": status,
                "cpu_percent": cpu,
                "db": rates,
                "db_raw": raw,
                "connections": dict(connections),
                "workers": workers,
            }
        )
        if self.options.verbose or len(self.samples) % 10 == 0:
            executed = sum(w["executed"] for w in workers.values())
            print(
                f"  t={now - self.t0:6.1f}s  queued {status.get('queued', 0):5d}  running "
                f"{status.get('running', 0):5d}  started {self.submitted:7d}  executions {executed:7d}  "
                f"cpu: machine {cpu['machine']:5.1f}% postgres {cpu.get('postgres', 0):5.1f}%  "
                f"db {rates.get('xacts_per_s', 0):8.0f} xact/s"
            )


# -- set-up ---------------------------------------------------------------------------------------


async def prepare(options: argparse.Namespace) -> tuple[PostgresDatabase, Runtime, list[str]]:
    admin = PostgresDatabase(options.dsn)
    await admin.open()
    await admin.execute(f'DROP SCHEMA IF EXISTS "{options.schema}" CASCADE')
    if options.workload == "leads":
        # Memory creates the vector extension when it can, in the first schema of its search
        # path. Created here first, it stays in public and survives the next run's DROP SCHEMA.
        with contextlib.suppress(Exception):
            await admin.execute("CREATE EXTENSION IF NOT EXISTS vector WITH SCHEMA public")
    await admin.close()
    # The figures at the end come from queries over the whole journal, which can take minutes.
    db = PostgresDatabase(options.dsn, schema=options.schema, min_size=2, max_size=40, command_timeout=900)
    await db.open()
    tenants = [f"tenant-{n:02d}" for n in range(options.tenants)]
    if options.workload == "support":
        runtime = Runtime(db)
        await runtime.migrate()
        runtime.register(support_graph())
        return db, runtime, tenants

    from lead_assignment.app import build_app
    from lead_assignment.data import seed

    app = await build_app(db)
    started = time.monotonic()
    for tenant in tenants:
        await seed(app.crm, app.memory, tenant)
    semaphore = asyncio.Semaphore(32)

    async def one(index: int) -> None:
        async with semaphore:
            await app.crm.seed(tenants[index % len(tenants)], "Lead", lead_id(index), lead_fields(index))

    await asyncio.gather(*(one(index) for index in range(options.leads)))
    print(f"seeded {options.leads} leads for {len(tenants)} tenants in {time.monotonic() - started:.0f}s")
    return db, app.runtime, tenants


async def reset_statistics(db: PostgresDatabase) -> bool:
    try:
        await db.execute("SELECT pg_stat_statements_reset()")
        return True
    except Exception:
        return False


# -- results --------------------------------------------------------------------------------------


def _ms(values: list[float] | None) -> list[float] | None:
    return [round(v * 1000, 1) for v in values] if values else None


async def percentiles(db: PostgresDatabase, sql: str, params: dict[str, Any]) -> dict[str, Any]:
    row = await db.fetch_one(
        f"SELECT count(*) AS n, avg(x) AS mean, "
        f"percentile_cont(ARRAY[0.5, 0.95, 0.99]) WITHIN GROUP (ORDER BY x) AS p, max(x) AS max FROM ({sql}) q",
        params,
    )
    if row is None or not row["n"]:
        return {"n": 0}
    p50, p95, p99 = row["p"]
    return {
        "n": int(row["n"]),
        "mean": round(float(row["mean"]), 4),
        "p50": round(float(p50), 4),
        "p95": round(float(p95), 4),
        "p99": round(float(p99), 4),
        "max": round(float(row["max"]), 4),
    }


async def analyse(test: Test) -> dict[str, Any]:
    db, o = test.db, test.options
    window = {"t0": test.t0 + o.warmup, "t1": test.submit_end}
    tool_latency = TOOL_LATENCY if o.workload == "support" else 0.0
    results: dict[str, Any] = {}

    rows = await db.fetch_all("SELECT status, count(*) AS n FROM hg_runs GROUP BY status")
    results["runs_by_status"] = {row["status"]: int(row["n"]) for row in rows}
    results["runs_started"] = test.submitted
    results["start_errors"] = test.submit_errors

    seconds = max(1e-6, window["t1"] - window["t0"])
    done = await db.fetch_one(
        "SELECT count(*) AS n, sum(superstep) AS steps FROM ("
        "  SELECT run_id, (checkpoint->>'superstep')::int AS superstep FROM hg_runs"
        "  WHERE status = 'completed' AND ended_at >= :t0 AND ended_at < :t1) q",
        window,
    )
    events = await db.fetch_one(
        "SELECT count(*) AS n, count(*) FILTER (WHERE type = 'call.started' AND payload->>'kind' = 'model') AS models "
        "FROM hg_journal WHERE ts >= :t0 AND ts < :t1",
        window,
    )
    assert done is not None
    assert events is not None
    results["steady_window_seconds"] = round(seconds, 1)
    results["throughput"] = {
        "runs_completed_per_s": round(int(done["n"]) / seconds, 1),
        "supersteps_per_s": round(int(done["steps"] or 0) / seconds, 1),
        "journal_events_per_s": round(int(events["n"]) / seconds, 1),
        "model_calls_per_s": round(int(events["models"]) / seconds, 1),
    }

    in_window = "created_at >= :t0 AND created_at < :t1 AND status = 'completed'"
    results["run_latency_s"] = await percentiles(
        db, f"SELECT ended_at - created_at AS x FROM hg_runs WHERE {in_window}", window
    )
    results["queue_wait_s"] = await percentiles(
        db, f"SELECT started_at - created_at AS x FROM hg_runs WHERE {in_window}", window
    )
    jittered = o.workload == "support" and o.model_jitter > 0
    params = {**window, "model": o.model_latency, "tool": tool_latency, "jittered": jittered}
    results["superstep_overhead_ms"] = await percentiles(
        db,
        f"""
        WITH runs AS (SELECT run_id FROM hg_runs WHERE {in_window} AND attempts = 1),
        marks AS (
            SELECT j.run_id, j.seq, j.ts, j.type,
                   lead(j.ts) OVER w AS next_ts, lead(j.seq) OVER w AS next_seq
            FROM hg_journal j JOIN runs USING (run_id)
            WHERE j.type IN ('superstep.started', 'run.completed')
            WINDOW w AS (PARTITION BY j.run_id ORDER BY j.seq)
        ),
        steps AS (
            SELECT run_id, seq, next_seq, next_ts - ts AS seconds FROM marks
            WHERE type = 'superstep.started' AND next_ts IS NOT NULL
        ),
        waits AS (
            SELECT s.run_id, s.seq,
                   count(*) FILTER (WHERE j.type = 'call.started' AND j.payload->>'kind' = 'model') AS models,
                   count(*) FILTER (WHERE j.type = 'call.started' AND j.payload->>'kind' = 'tool') AS tools,
                   -- What the scripted model says each call took: with jitter, calls differ.
                   COALESCE(sum((j.payload->'output'->>'latency_ms')::float8)
                            FILTER (WHERE j.type = 'call.completed'), 0) / 1000 AS model_s
            FROM steps s JOIN hg_journal j
              ON j.run_id = s.run_id AND j.seq > s.seq AND j.seq < s.next_seq
             AND j.type IN ('call.started', 'call.completed')
            GROUP BY s.run_id, s.seq
        )
        SELECT (s.seconds
                - CASE WHEN :jittered THEN COALESCE(w.model_s, 0) ELSE COALESCE(w.models, 0) * :model::float8 END
                - COALESCE(w.tools, 0) * :tool::float8) * 1000 AS x
        FROM steps s LEFT JOIN waits w USING (run_id, seq)
        """,
        params,
    )
    shape = await db.fetch_one(
        f"""
        SELECT avg(n) AS events, avg(models) AS models, avg(steps) AS steps FROM (
            SELECT j.run_id, count(*) AS n,
                   count(*) FILTER (WHERE j.type = 'call.started' AND j.payload->>'kind' = 'model') AS models,
                   count(*) FILTER (WHERE j.type = 'superstep.started') AS steps
            FROM hg_journal j JOIN (SELECT run_id FROM hg_runs WHERE {in_window} AND attempts = 1) r USING (run_id)
            GROUP BY j.run_id
        ) q
        """,
        window,
    )
    if shape is not None and shape["events"] is not None:
        results["per_run"] = {
            "journal_events": round(float(shape["events"]), 1),
            "model_calls": round(float(shape["models"]), 1),
            "supersteps": round(float(shape["steps"]), 1),
            "model_wait_s": round(float(shape["models"]) * o.model_latency, 3),
        }

    duplicates = await db.fetch_val(
        "SELECT count(*) FROM (SELECT run_id FROM hg_journal WHERE type = 'run.completed' "
        "GROUP BY run_id HAVING count(*) > 1) q"
    )
    results["correctness"] = {"runs_completed_twice": int(duplicates)}
    if o.workload == "leads":
        # A run writes its lead's qualification, and then its owner when a rep can take the
        # lead. Each write must reach the CRM exactly once, also when a worker died mid-run.
        writes = await db.fetch_one(
            """
            WITH runs AS (
                SELECT tenant_id, input->>'lead_id' AS lead_id,
                       CASE WHEN checkpoint->'state'->>'outcome' = 'assigned' THEN 2 ELSE 1 END AS expected
                FROM hg_runs WHERE status = 'completed'
            ),
            written AS (
                SELECT tenant_id, record_id AS lead_id, count(*) AS n FROM hg_sim_writes
                WHERE object_type = 'Lead' AND actor LIKE 'api:%' AND replay = 0
                GROUP BY tenant_id, record_id
            )
            SELECT count(*) AS runs,
                   count(*) FILTER (WHERE r.expected = 2) AS assigned,
                   count(*) FILTER (WHERE coalesce(w.n, 0) > r.expected) AS duplicated,
                   count(*) FILTER (WHERE coalesce(w.n, 0) < r.expected) AS missing,
                   coalesce(sum(w.n), 0) AS writes
            FROM runs r LEFT JOIN written w USING (tenant_id, lead_id)
            """
        )
        assert writes is not None
        results["correctness"].update(
            {
                "completed_runs_checked": int(writes["runs"]),
                "runs_that_assigned_their_lead": int(writes["assigned"]),
                "crm_writes": int(writes["writes"]),
                "leads_written_more_than_once": int(writes["duplicated"]),
                "leads_missing_a_write": int(writes["missing"]),
            }
        )

    results["recovery"] = []
    for kill in test.kills:
        held = kill["held"]
        if not held:
            results["recovery"].append({"worker": kill["worker"], "held": 0})
            continue
        ids = {f"r{n}": run_id for n, run_id in enumerate(held)}
        clause = ", ".join(f":{key}" for key in ids)
        params = {"at": kill["at"], **ids}
        resumed = f"""
            SELECT j.run_id, min(j.ts) AS ts FROM hg_journal j
            WHERE j.run_id IN ({clause}) AND j.type = 'run.started' AND j.ts > :at GROUP BY j.run_id
        """
        taken = await percentiles(db, f"SELECT ts - :at AS x FROM ({resumed}) r", params)
        finished = await percentiles(
            db,
            f"SELECT ended_at - :at AS x FROM hg_runs WHERE run_id IN ({clause}) AND status = 'completed'",
            params,
        )
        status = await db.fetch_all(
            f"SELECT status, count(*) AS n FROM hg_runs WHERE run_id IN ({clause}) GROUP BY status",
            ids,
        )
        repeated = await db.fetch_val(
            f"SELECT count(*) FROM hg_journal WHERE run_id IN ({clause}) AND type = 'call.started' "
            "AND payload->>'resumed' = 'true'",
            ids,
        )
        results["recovery"].append(
            {
                "worker": kill["worker"],
                "at_s": round(kill["at"] - test.t0, 1),
                "held": len(held),
                "final_status": {row["status"]: int(row["n"]) for row in status},
                "taken_over_after_s": taken,
                "completed_after_s": finished,
                "calls_in_flight_made_again": int(repeated),
            }
        )

    results["database"] = await database_figures(test)
    return results


async def database_figures(test: Test) -> dict[str, Any]:
    db = test.db
    figures: dict[str, Any] = {}
    sizes = await db.fetch_all(
        """
        SELECT c.relname AS name, pg_total_relation_size(c.oid) AS bytes, c.reltuples AS rows
        FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
        WHERE n.nspname = :schema AND c.relkind = 'r'
        ORDER BY pg_total_relation_size(c.oid) DESC LIMIT 8
        """,
        {"schema": test.options.schema},
    )
    figures["largest_tables_mb"] = {row["name"]: round(int(row["bytes"]) / 2**20, 1) for row in sizes}
    runs = await db.fetch_val("SELECT count(*) FROM hg_runs")
    journal = await db.fetch_val("SELECT pg_total_relation_size('hg_journal')")
    if runs:
        figures["journal_bytes_per_run"] = round(int(journal) / int(runs))
    steady = [s for s in test.samples if test.options.warmup <= s["t"] <= test.submit_end - test.t0]
    if steady:

        def mean(path: tuple[str, str]) -> float:
            values = [s[path[0]].get(path[1], 0.0) for s in steady]
            return round(sum(values) / len(values), 1)

        figures["steady_state"] = {
            "transactions_per_s": mean(("db", "xacts_per_s")),
            "rows_inserted_per_s": mean(("db", "tup_inserted_per_s")),
            "rows_updated_per_s": mean(("db", "tup_updated_per_s")),
            "wal_mb_per_s": round(mean(("db", "wal_per_s")) / 2**20, 2),
            "connections": max(s["connections"]["total"] for s in steady),
            "cpu_percent_postgres": mean(("cpu_percent", "postgres")),
            "cpu_percent_machine": mean(("cpu_percent", "machine")),
            "cpu_percent_load_generator": mean(("cpu_percent", "load-generator")),
            "cpu_percent_workers": round(
                sum(sum(v for k, v in s["cpu_percent"].items() if k.startswith("worker-")) for s in steady)
                / len(steady),
                1,
            ),
            "running_runs": round(sum(s["runs"].get("running", 0) for s in steady) / len(steady)),
            "queued_runs": round(sum(s["runs"].get("queued", 0) for s in steady) / len(steady)),
            "worker_loop_lag_p50_ms": round(
                max((w["loop_lag_p50_ms"] for s in steady for w in s["workers"].values()), default=0.0), 1
            ),
            "worker_rss_mb_max": max(
                (w["rss_mb"] for s in steady for w in s["workers"].values()), default=0.0
            ),
        }
    figures["top_statements"] = test.top_statements
    return figures


HARNESS_QUERIES = (
    "SELECT count(*) FROM hg_runs WHERE status IN",
    "SELECT status, count(*) AS n FROM hg_runs",
    "SELECT xact_commit",
    "SELECT count(*) AS total, count(*) FILTER",
    "SELECT pg_stat_statements_reset",
    "SELECT run_id FROM hg_runs WHERE lease_owner",
)


async def top_statements(db: PostgresDatabase) -> list[dict[str, Any]] | str:
    """The statements that cost Postgres the most time, leaving out the load test's own."""
    try:
        rows = await db.fetch_all(
            """
            SELECT regexp_replace(query, '\\s+', ' ', 'g') AS query, calls, total_exec_time AS total_ms,
                   mean_exec_time AS mean_ms
            FROM pg_stat_statements WHERE dbid = (SELECT oid FROM pg_database WHERE datname = current_database())
            ORDER BY total_exec_time DESC LIMIT 40
            """
        )
    except Exception:
        return "pg_stat_statements is not installed"
    found = []
    for row in rows:
        query = str(row["query"]).strip()
        if query.startswith(HARNESS_QUERIES):
            continue
        found.append(
            {
                "query": query[:160],
                "calls": int(row["calls"]),
                "total_s": round(float(row["total_ms"]) / 1000, 1),
                "mean_ms": round(float(row["mean_ms"]), 3),
            }
        )
    return found[:12]


def machine_facts() -> tuple[str, float]:
    """The CPU model and the memory of the machine, from /proc (Linux)."""
    cpu_model = ""
    with contextlib.suppress(OSError):
        for line in Path("/proc/cpuinfo").read_text().splitlines():
            if line.startswith("model name"):
                cpu_model = line.split(":", 1)[1].strip()
                break
    memory_gb = 0.0
    with contextlib.suppress(OSError, ValueError, IndexError):
        memory_gb = int(Path("/proc/meminfo").read_text().split()[1]) / 2**20
    return cpu_model, memory_gb


async def environment(db: PostgresDatabase) -> dict[str, Any]:
    cpu_model, memory_gb = machine_facts()
    settings = await db.fetch_all(
        "SELECT name, current_setting(name) AS value FROM pg_settings WHERE name IN ('max_connections', "
        "'shared_buffers', 'synchronous_commit', 'fsync', 'wal_level', 'max_wal_size', 'checkpoint_timeout')"
    )
    return {
        "cpus": os.cpu_count(),
        "cpu_model": cpu_model,
        "memory_gb": round(memory_gb, 1),
        "python": platform.python_version(),
        "postgres": await db.fetch_val("SHOW server_version"),
        "postgres_settings": {row["name"]: row["value"] for row in settings},
    }


def _p(stats: dict[str, Any], scale: float = 1.0, unit: str = "s", digits: int = 2) -> str:
    if not stats.get("n"):
        return "no data"
    return ", ".join(f"{key} {stats[key] * scale:.{digits}f} {unit}" for key in ("p50", "p95", "p99"))


def summary(result: dict[str, Any]) -> str:
    """The results as a short Markdown report."""
    o, r = result["options"], result["results"]
    load = (
        f"a burst of {o['burst']:,} runs"
        if o["burst"]
        else f"{o['inflight']:,} runs kept open for {o['duration']:g} s"
        + (f" (reached over {o['ramp']:g} s)" if o.get("ramp") else "")
    )
    kills = f", {len(r['recovery'])} worker(s) killed" if r["recovery"] else ""
    throughput = r["throughput"]
    db = r["database"]
    steady = db.get("steady_state") or {}
    per_run = r.get("per_run") or {}
    statuses = ", ".join(f"{count:,} {status}" for status, count in sorted(r["runs_by_status"].items()))
    rows = [
        ("Runs", f"{r['runs_started']:,} started: {statuses}"),
        (
            "Throughput",
            f"{throughput['runs_completed_per_s']} runs/s, {throughput['model_calls_per_s']} model calls/s, "
            f"{throughput['journal_events_per_s']:,.0f} journal events/s (steady {r['steady_window_seconds']:g} s)",
        ),
        (
            "Run latency",
            _p(r["run_latency_s"])
            + f" (of which waiting for the model {per_run.get('model_wait_s', '?')} s)",
        ),
        ("Queue wait", _p(r["queue_wait_s"])),
        ("Framework time per superstep", _p(r["superstep_overhead_ms"], unit="ms", digits=0)),
        (
            "Per run",
            f"{per_run.get('supersteps')} supersteps, {per_run.get('model_calls')} model calls, "
            f"{per_run.get('journal_events')} journal events, {db.get('journal_bytes_per_run', 0):,} journal bytes",
        ),
        (
            "Database",
            f"{steady.get('transactions_per_s', 0):,.0f} transactions/s, "
            f"{steady.get('rows_inserted_per_s', 0):,.0f} rows inserted/s, "
            f"{steady.get('wal_mb_per_s', 0)} MB/s WAL, {steady.get('connections', 0)} connections",
        ),
        (
            "CPU, % of one core",
            f"Postgres {steady.get('cpu_percent_postgres', 0):.0f}, workers {steady.get('cpu_percent_workers', 0):.0f}, "
            f"load generator {steady.get('cpu_percent_load_generator', 0):.0f}; "
            f"whole machine {steady.get('cpu_percent_machine', 0):.0f}% busy",
        ),
        (
            "Runs in flight",
            f"{steady.get('running_runs', 0):,} executing, {steady.get('queued_runs', 0):,} queued (mean)",
        ),
        (
            "Correctness",
            ", ".join(f"{key.replace('_', ' ')} {value:,}" for key, value in r["correctness"].items()),
        ),
    ]
    for kill in r["recovery"]:
        if not kill.get("held"):
            rows.append((f"Worker {kill['worker']} killed", "it held no runs"))
            continue
        final = ", ".join(f"{count} {status}" for status, count in sorted(kill["final_status"].items()))
        rows.append(
            (
                f"Worker {kill['worker']} killed at {kill['at_s']:g} s",
                f"held {kill['held']} runs; taken over after {_p(kill['taken_over_after_s'], digits=1)}; "
                f"final status {final}; in-flight calls made again {kill['calls_in_flight_made_again']}",
            )
        )
    lines = [
        f"## {o['workload']}: {o['workers']} workers x {o['concurrency']:,} slots, {load}, "
        f"model calls take {o['model_latency']:g} s{_jitter(o)}{kills}",
        "",
        "| | |",
        "|---|---|",
        *(f"| {name} | {value} |" for name, value in rows),
    ]
    if isinstance(db.get("top_statements"), list) and db["top_statements"]:
        lines += ["", "| calls | total s | mean ms | statement |", "|---:|---:|---:|---|"]
        for row in db["top_statements"][:8]:
            query = row["query"].replace("|", "\\|")[:110]
            lines.append(f"| {row['calls']:,} | {row['total_s']} | {row['mean_ms']} | `{query}` |")
    return "\n".join(lines) + "\n"


# -- main -------------------------------------------------------------------------------------------


def clean_workdir(workdir: Path) -> None:
    workdir.mkdir(parents=True, exist_ok=True)
    for old in list(workdir.glob("worker-*.jsonl")) + list(workdir.glob("worker-*.log")):
        old.unlink()


def write_results(out: Path, result: dict[str, Any], text: str) -> None:
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(result, indent=1, default=str))
    out.with_suffix(".md").write_text(text)


async def main(options: argparse.Namespace) -> None:
    db, runtime, tenants = await prepare(options)
    workdir = Path(options.workdir)
    clean_workdir(workdir)
    test = Test(options=options, db=db, runtime=runtime, tenants=tenants, workdir=workdir)
    statements = await reset_statistics(db)
    starting = [test.start_worker() for _ in range(options.workers)]
    await test.wait_ready(starting)
    print(
        f"{options.workers} workers are up; pg_stat_statements {'reset' if statements else 'not available'}"
    )

    test.t0 = time.time()
    sampler = asyncio.create_task(test.sample_forever())
    kills = []
    for spec in options.kill:
        index, _, at = spec.partition("@")
        kills.append(asyncio.create_task(_kill_later(test, int(index), float(at))))
    try:
        if options.burst:
            await test.start_runs(options.burst)
            test.submit_end = time.time()
            print(f"  started {options.burst} runs in {test.submit_end - test.t0:.1f}s")
        else:
            await test.keep_inflight(test.t0 + options.duration)
            test.submit_end = time.time()
        deadline = time.time() + options.drain_timeout
        while time.time() < deadline:
            if not await test.open_runs():
                break
            await asyncio.sleep(0.5)
        drained = time.time()
        left = await test.open_runs()
        print(f"  t={drained - test.t0:6.1f}s  {'all runs ended' if not left else f'{left} runs still open'}")
    finally:
        for task in kills:
            task.cancel()
        sampler.cancel()
        test.stop_workers()

    if options.burst:
        # A burst has no steady state: the window is the whole test.
        options.warmup = 0.0
        test.submit_end = drained
    test.top_statements = await top_statements(db)
    results = await analyse(test)
    results["drain_seconds_after_last_start"] = (
        round(drained - test.submit_end, 1) if not options.burst else None
    )
    results["burst_seconds_to_finish"] = round(drained - test.t0, 1) if options.burst else None
    result = {
        "options": {key: value for key, value in vars(options).items() if key not in ("dsn",)},
        "environment": await environment(db),
        "results": results,
        "samples": [{k: v for k, v in s.items() if k != "db_raw"} for s in test.samples],
    }
    out = Path(options.out or workdir / f"{options.workload}-{int(test.t0)}.json")
    text = summary(result)
    write_results(out, result, text)
    print()
    print(text)
    print(f"results: {out}")
    await db.close()


def _jitter(options: dict[str, Any]) -> str:
    jitter = float(options.get("model_jitter") or 0)
    return f" ± {jitter:.0%}" if jitter > 0 else ""


async def _kill_later(test: Test, index: int, at: float) -> None:
    await asyncio.sleep(max(0.0, test.t0 + at - time.time()))
    await test.kill(index)


def parse(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--dsn", default=os.environ.get("HONEYGUIDE_DATABASE_URL", DEFAULT_DSN))
    parser.add_argument("--schema", default="loadtest", help="dropped and created again (default: loadtest)")
    parser.add_argument("--workload", choices=("support", "leads"), default="support")
    parser.add_argument("--workers", type=int, default=4, help="worker processes (default: 4)")
    parser.add_argument("--concurrency", type=int, default=1250, help="runs each worker executes at a time")
    parser.add_argument("--pool", type=int, default=20, help="database connections per worker (default: 20)")
    parser.add_argument("--poll-interval", type=float, default=0.05)
    parser.add_argument("--claim-batch", type=int, default=8, help="most runs a worker claims at a time")
    parser.add_argument(
        "--model-latency", type=float, default=1.0, help="seconds per model call (default: 1)"
    )
    parser.add_argument(
        "--model-jitter",
        type=float,
        default=0.0,
        help="support workload: each model call takes --model-latency times a factor drawn evenly "
        "between 1 - JITTER and 1 + JITTER (default: 0, every call takes the same time)",
    )
    parser.add_argument("--lease-seconds", type=float, default=30.0)
    parser.add_argument("--heartbeat-seconds", type=float, default=10.0)
    parser.add_argument("--tenants", type=int, default=10)
    parser.add_argument("--inflight", type=int, default=1000, help="runs to keep open (default: 1000)")
    parser.add_argument("--duration", type=float, default=120.0, help="seconds to keep starting runs")
    parser.add_argument("--ramp", type=float, default=0.0, help="seconds over which to reach --inflight")
    parser.add_argument("--warmup", type=float, default=20.0, help="seconds left out of the figures")
    parser.add_argument("--burst", type=int, default=0, help="start this many runs at once instead")
    parser.add_argument("--max-start-batch", type=int, default=500)
    parser.add_argument("--leads", type=int, default=20000, help="leads to seed for the leads workload")
    parser.add_argument(
        "--kill", action="append", default=[], metavar="WORKER@SECONDS", help="SIGKILL a worker, e.g. 0@60"
    )
    parser.add_argument("--restart", action="store_true", help="start a new worker for each one killed")
    parser.add_argument("--restart-delay", type=float, default=5.0)
    parser.add_argument("--drain-timeout", type=float, default=300.0)
    parser.add_argument("--workdir", default=str(HERE / "out"))
    parser.add_argument("--out", help="results file (default: <workdir>/<workload>-<time>.json)")
    parser.add_argument("--verbose", action="store_true", help="print a line every second")
    return parser.parse_args(argv)


if __name__ == "__main__":
    asyncio.run(main(parse()))
