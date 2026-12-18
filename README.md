<p align="center"><img src="assets/honeyguide.svg" width="128" alt="Honeyguide"></p>

# Honeyguide

An open-source framework for reliable AI agents: durable orchestration, governed
write-back, evaluation, memory and model routing, all on one journal.

A honeyguide is a bird that leads others to honey.

The first release is 0.1.0. All five areas work, and the
[status page](https://agncrow.github.io/honeyguide/status/) says exactly what is
available, what is not, and what the known limits are.

- [Documentation](https://agncrow.github.io/honeyguide/)
- [Getting started](https://agncrow.github.io/honeyguide/getting-started/)
- [Examples](https://agncrow.github.io/honeyguide/examples/), which are runnable files in
  [`examples/`](examples)

## A quick look

A workflow is a graph of nodes over a typed state. The runtime journals everything a run
does, so a run survives the death of its worker and can wait for days without holding a
process.

```python
import asyncio
from typing import Annotated, Any

from pydantic import BaseModel

from honeyguide.core import END, START, Context, Graph, Scope, append, step
from honeyguide.runtime import Runtime


class OrderState(BaseModel):
    order_id: str
    log: Annotated[list[str], append] = []


@step
async def load_order(order_id: str) -> dict[str, Any]:
    # A step's result is journaled. Once it has finished it is never run again.
    return {"id": order_id, "total": 42.5}


async def confirm(ctx: Context, state: OrderState) -> dict[str, Any]:
    order = await load_order(ctx, state.order_id)
    return {"log": [f"confirmed {order['id']}"]}


async def wait_for_delivery(ctx: Context, state: OrderState) -> dict[str, Any]:
    # Parks the run for up to two weeks. No worker is held while it waits.
    await ctx.wait_signal("delivered", timeout=14 * 86_400)
    return {"log": ["delivered"]}


async def main() -> None:
    graph = Graph("order", OrderState)
    graph.add_node("confirm", confirm)
    graph.add_node("wait_for_delivery", wait_for_delivery)
    graph.add_edge(START, "confirm")
    graph.add_edge("confirm", "wait_for_delivery")
    graph.add_edge("wait_for_delivery", END)

    runtime = await Runtime.open("sqlite:///orders.db")
    await runtime.migrate()
    runtime.register(graph)

    run = await runtime.run("order", {"order_id": "A-100"}, scope=Scope.system("acme"))
    print(run.status.value)  # waiting

    await runtime.signal(run.run_id, "delivered")
    run = await runtime.drive(run.run_id)
    print(run.status.value, run.result["log"])  # completed ['confirmed A-100', 'delivered']

    await runtime.close()


asyncio.run(main())
```

To try it, clone the repository and run one of the examples:

```bash
git clone https://github.com/agncrow/honeyguide.git
cd honeyguide
uv sync
uv run python examples/quickstart/first_workflow.py
uv run python examples/quickstart/crash_and_resume.py
uv run python examples/write-back/first_action.py
uv run python examples/memory/first_retrieval.py
uv run python examples/routing/first_route.py
uv run python examples/evals/first_suite.py
uv run python -m lead_assignment
```

The second example kills a worker process in the middle of a run and lets another worker
finish it. The third changes a record in a simulated CRM through governed write-back:
the change is checked, decided by policy, written once and recorded in a ledger. The
fourth stores documents in memory and retrieves them from a workflow, with the source
and the trust label of every passage. The fifth sends a model call through the router,
which picks a model from a catalog and says why. The sixth runs a suite of eval cases
five times each and prints the pass rates with their confidence intervals. The last one
is the reference application: it assigns five sales leads in a simulated CRM with all of
the above, and the writes for the one lead whose text carries planted instructions wait
for a person.

## Where Honeyguide fits

Honeyguide is a complete agent framework for Python. You write your agents directly
against it, and you do not need LangChain or LangGraph underneath. It sits at the same
layer as LangGraph, Pydantic AI and the OpenAI Agents SDK.

What is different is how much of the stack it covers. An agent that runs in production
needs more than an orchestration library, and teams usually assemble the rest from
separate tools. Honeyguide provides those parts as one runtime:

| What a production agent needs | A typical stack today | In Honeyguide |
|---|---|---|
| Multi-agent orchestration that survives crashes and restarts | An agent framework such as LangGraph, plus a durable execution engine such as Temporal | `honeyguide-core` and `honeyguide-runtime` |
| Safe writes to live systems | Custom code, written again by each team | `honeyguide-actions` |
| Evaluation, regression tests and trace debugging | A separate service such as LangSmith | `honeyguide-evals` |
| Memory and retrieval | A vector database and glue code | `honeyguide-context` |
| Model routing across providers | A gateway such as LiteLLM | `honeyguide-routing` |

Every part records into the same journal in Postgres, so one record of a run serves as
its durability log, its audit trail, its trace and its evaluation case. Postgres is the
only service Honeyguide requires.

Honeyguide is aimed at agents that change real business systems, such as a CRM, a billing
system or a ticketing system, where a duplicated or wrong write has a cost. For an
assistant that only reads and answers, a lighter framework is enough.

If you already use another framework, you do not have to migrate to benefit. The
write-back and evaluation packages are designed to run on their own next to it. Adapters
for LangGraph, Pydantic AI and the OpenAI Agents SDK are planned and are not part of the
first release.

## Licence

Honeyguide is licensed under either of the MIT licence ([LICENSE-MIT](LICENSE-MIT)) or the
Apache licence, version 2.0 ([LICENSE-APACHE](LICENSE-APACHE)), at your option.

## Contributing

Outside pull requests are not accepted at this time. See [CONTRIBUTING.md](CONTRIBUTING.md)
for how to ask for access.
