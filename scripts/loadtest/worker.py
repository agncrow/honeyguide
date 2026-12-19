"""One worker process of the load test. ``run.py`` starts several of them.

It does what ``honeyguide worker`` does (a :class:`~honeyguide.runtime.worker.Worker`,
plus the action plane's housekeeping for the ``leads`` workload) on a connection pool of a
chosen size, and once a second it appends a line of JSON with its own figures to a file:
runs executed, runs active, model calls and how late its event loop wakes up.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import os
import signal
import time
from pathlib import Path
from typing import Any

from workloads import LatencyModel, ModelStats, support_graph

from honeyguide.core.db.postgres import PostgresDatabase
from honeyguide.runtime import Runtime, RuntimeSettings


class LoopLag:
    """How late the event loop wakes a task that sleeps 50 ms. High lag means a busy CPU."""

    def __init__(self) -> None:
        self.samples: list[float] = []

    async def watch(self) -> None:
        loop = asyncio.get_running_loop()
        while True:
            start = loop.time()
            await asyncio.sleep(0.05)
            self.samples.append(max(0.0, loop.time() - start - 0.05))

    def take(self) -> tuple[float, float]:
        samples, self.samples = sorted(self.samples), []
        if not samples:
            return 0.0, 0.0
        return samples[len(samples) // 2] * 1000, samples[-1] * 1000


def append_line(path: Path, line: str) -> None:
    with path.open("a") as handle:
        handle.write(line + "\n")


def rss_mb() -> float:
    with contextlib.suppress(OSError):
        pages = int(Path("/proc/self/statm").read_text().split()[1])
        return pages * os.sysconf("SC_PAGE_SIZE") / 2**20
    return 0.0


async def build(options: argparse.Namespace, db: PostgresDatabase) -> tuple[Runtime, Any, Any]:
    settings = RuntimeSettings(
        lease_seconds=options.lease_seconds, heartbeat_seconds=options.heartbeat_seconds
    )
    if options.workload == "support":
        model = LatencyModel(options.model_latency, options.model_jitter)
        runtime = Runtime(db, model=model, settings=settings)
        runtime.register(support_graph())
        return runtime, None, model.stats
    from lead_assignment.app import build_app

    app = await build_app(db, runtime_settings=settings)
    assert app.router is not None
    provider = app.router.providers["scripted"]
    for model_id in ("small", "large"):
        provider.latency(model_id, options.model_latency * 1000)  # type: ignore[attr-defined]
    return app.runtime, app.plane, provider


async def report(options: argparse.Namespace, worker: Any, model: Any, lag: LoopLag) -> None:
    """Append this worker's figures to its stats file once a second."""
    path = Path(options.stats)
    calls = 0
    while True:
        await asyncio.sleep(1.0)
        if isinstance(model, ModelStats):
            calls, in_flight, peak = model.calls, model.in_flight, model.peak_in_flight
        else:  # the reference application's MockProvider keeps a list of calls: count and drop them
            calls += len(model.calls)
            model.calls.clear()
            in_flight = peak = -1
        lag_p50, lag_max = lag.take()
        line = {
            "t": time.time(),
            "pid": os.getpid(),
            "owner": worker.owner,
            "executed": worker.executed,
            "active": len(worker._active),
            "model_calls": calls,
            "model_in_flight": in_flight,
            "model_peak_in_flight": peak,
            "loop_lag_p50_ms": round(lag_p50, 2),
            "loop_lag_max_ms": round(lag_max, 2),
            "rss_mb": round(rss_mb(), 1),
        }
        append_line(path, json.dumps(line))


async def main(options: argparse.Namespace) -> None:
    db = PostgresDatabase(options.dsn, schema=options.schema, min_size=2, max_size=options.pool)
    await db.open()
    runtime, plane, model = await build(options, db)
    worker = runtime.worker(
        concurrency=options.concurrency, poll_interval=options.poll_interval, claim_batch=options.claim_batch
    )
    loop = asyncio.get_running_loop()
    for number in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(number, worker.request_stop)
    lag = LoopLag()
    helpers = [asyncio.create_task(lag.watch()), asyncio.create_task(report(options, worker, model, lag))]
    if plane is not None:
        helpers.append(asyncio.create_task(plane.sweep_forever(interval=5.0)))
    try:
        await worker.run(grace_seconds=options.grace)
    finally:
        for task in helpers:
            task.cancel()
        await asyncio.gather(*helpers, return_exceptions=True)
        await runtime.close()
        await db.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--dsn", required=True)
    parser.add_argument("--schema", required=True)
    parser.add_argument("--workload", choices=("support", "leads"), required=True)
    parser.add_argument("--concurrency", type=int, required=True)
    parser.add_argument("--pool", type=int, default=20)
    parser.add_argument("--poll-interval", type=float, default=0.05)
    parser.add_argument("--claim-batch", type=int, default=8)
    parser.add_argument("--model-latency", type=float, default=1.0)
    parser.add_argument("--model-jitter", type=float, default=0.0)
    parser.add_argument("--lease-seconds", type=float, default=30.0)
    parser.add_argument("--heartbeat-seconds", type=float, default=10.0)
    parser.add_argument("--grace", type=float, default=20.0)
    parser.add_argument("--stats", required=True)
    asyncio.run(main(parser.parse_args()))
