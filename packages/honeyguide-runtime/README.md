<p align="center"><img src="https://raw.githubusercontent.com/agncrow/honeyguide/main/assets/honeyguide.svg" width="96" alt="Honeyguide"></p>

# honeyguide-runtime

Durable execution for AI agent workflows. Every step of a run is written to a journal in
your database, so a run survives a crash or a deploy, waits days for a person without
holding a process, and can be replayed later to see what it did.

- **A journal in Postgres or SQLite**: a checkpoint after every step, and resume after a
  worker dies. Once a call's result is in the journal, it is not made again.
- **Workers with leases**: any number of workers claim runs, keep their leases alive with
  heartbeats, and take over a run whose worker died once its lease expires. A worker
  that lost its lease cannot write.
- **Waiting without a worker**: timers and signals pause a run until a time or an answer
  comes, with deadlines that survive restarts.
- **Operating runs**: idempotent start, cancel, retry, priorities, delayed start, and fair
  claiming across tenants with a concurrency limit per tenant.
- **Triggers**: application events with de-duplication, and schedules by interval or cron.
- **Versions**: a run stays on the version of the workflow it started with, several
  versions run side by side, and code that changed without a new version is detected.
- **Bounds**: budgets for iterations, time, tokens, cost and tool calls, and a step limit
  on every graph.
- **Traces and replay**: the journal as a trace with every call, its usage and
  OpenTelemetry spans. Replay a recorded run, or fork it at one call.

## Install

```bash
pip install honeyguide-runtime
pip install "honeyguide-runtime[postgres]"  # with the Postgres driver
```

SQLite is built in and needs no server: `Runtime.open()` keeps the journal in a SQLite
file that it sets up itself, which is enough on one machine. Postgres is the database
for a service with many workers. Most projects install
[`honeyguide`](https://pypi.org/project/honeyguide/), which brings every Honeyguide
package and the `honeyguide` command, including `honeyguide worker`.

## A quick look

A workflow that prices an order and then waits for a person to approve it. It needs no
model and no server:

```python
import asyncio
from typing import Any

from pydantic import BaseModel

from honeyguide.core import END, START, Context, Graph, step
from honeyguide.runtime import Runtime


class Order(BaseModel):
    order_id: str
    total: float = 0.0
    approved: bool = False


@step
async def price_order(order_id: str) -> float:
    """Once its result is in the journal, a worker that takes over reads it from there."""
    return 42.50


async def price(ctx: Context, state: Order) -> dict[str, Any]:
    return {"total": await price_order(ctx, state.order_id)}


async def approve(ctx: Context, state: Order) -> dict[str, Any]:
    # The run pauses here, for up to a week, and no worker is held while it waits.
    decision = await ctx.wait_signal("approval", timeout=7 * 86_400)
    return {"approved": bool(decision and decision["approved"])}


async def main() -> None:
    graph = Graph("order", Order)
    graph.add_node("price", price)
    graph.add_node("approve", approve)
    graph.add_edge(START, "price")
    graph.add_edge("price", "approve")
    graph.add_edge("approve", END)

    # The journal is the SQLite file honeyguide.db, created and set up on first use.
    # Runtime.open("postgresql://...") puts it in Postgres instead.
    runtime = await Runtime.open()
    runtime.register(graph)

    run = await runtime.run("order", {"order_id": "A-100"})
    print(run.status.value)  # waiting

    # Later, from any process: the answer arrives and the run goes on from its checkpoint.
    await runtime.signal(run.run_id, "approval", {"approved": True})
    run = await runtime.drive(run.run_id)
    print(run.status.value, run.result)
    # completed {'order_id': 'A-100', 'total': 42.5, 'approved': True}

    await runtime.close()


asyncio.run(main())
```

In production, workers execute the runs: `runtime.worker()` in your own process, or the
`honeyguide worker` command, on as many machines as you need.

## Learn more

- [Durable workflows](https://agncrow.github.io/honeyguide/guides/workflows/)
- [Tutorial: crash recovery](https://agncrow.github.io/honeyguide/tutorials/crash-recovery/)
- [Tutorial: human-in-the-loop](https://agncrow.github.io/honeyguide/tutorials/human-in-the-loop/)
- [Workers and scaling](https://agncrow.github.io/honeyguide/deployment/workers/)
- [Reliability guarantees](https://agncrow.github.io/honeyguide/architecture/guarantees/)
- [API reference](https://agncrow.github.io/honeyguide/reference/runtime/)

## Part of Honeyguide

Honeyguide is an open-source Python framework for reliable AI agents: durable workflows,
safe actions, memory, evaluation and model routing, on one runtime and one execution
journal. It is an early release, and the
[status page](https://agncrow.github.io/honeyguide/status/) says what is available and
the known limits.

| Package | What it holds |
|---|---|
| [`honeyguide`](https://pypi.org/project/honeyguide/) | All of the packages below, and the `honeyguide` command |
| [`honeyguide-core`](https://pypi.org/project/honeyguide-core/) | Graphs, state, agents, tools, steps and the journal's records |
| [`honeyguide-runtime`](https://pypi.org/project/honeyguide-runtime/) | Durable execution, workers, schedules, traces and replay |
| [`honeyguide-actions`](https://pypi.org/project/honeyguide-actions/) | Safe actions: governed writes to systems of record |
| [`honeyguide-context`](https://pypi.org/project/honeyguide-context/) | Memory and retrieval |
| [`honeyguide-routing`](https://pypi.org/project/honeyguide-routing/) | The model router and the provider adapters |
| [`honeyguide-evals`](https://pypi.org/project/honeyguide-evals/) | Eval suites, gates and the pages that show traces |

## Licence

Licensed under either of the MIT licence
([LICENSE-MIT](https://github.com/agncrow/honeyguide/blob/main/LICENSE-MIT)) or the Apache
licence, version 2.0
([LICENSE-APACHE](https://github.com/agncrow/honeyguide/blob/main/LICENSE-APACHE)), at your
option.
