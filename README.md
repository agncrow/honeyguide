<p align="center"><img src="assets/honeyguide.svg" width="128" alt="Honeyguide"></p>

# Honeyguide

An open-source Python framework for AI agents you can trust with live systems. Durable
workflows, safe actions, memory, evaluation and model routing, in one runtime and on one
journal.

Version 0.2.0 is an early release. The
[status page](https://agncrow.github.io/honeyguide/status/) says what is available, what
is not, and the known limits.

[Documentation](https://agncrow.github.io/honeyguide/) ·
[Getting started](https://agncrow.github.io/honeyguide/getting-started/) ·
[Examples](https://agncrow.github.io/honeyguide/examples/) ·
[Status](https://agncrow.github.io/honeyguide/status/) ·
[PyPI](https://pypi.org/project/honeyguide/)

## Install

```bash
pip install honeyguide
```

Honeyguide needs Python 3.11 or newer. Extras add the Postgres driver
(`honeyguide[postgres]`), the Claude SDK (`honeyguide[anthropic]`), the Cedar policy engine
(`honeyguide[cedar]`) or all three (`honeyguide[all]`).
[Installation](https://agncrow.github.io/honeyguide/getting-started/installation/) also
shows how to run the examples from a clone.

## A quick look

An agent with a tool and a validated, structured answer, run with one call:

```python
from typing import Literal

from pydantic import BaseModel

from honeyguide.core import Agent

model = "anthropic:claude-opus-5-5"  # reads ANTHROPIC_API_KEY


class Triage(BaseModel):
    category: Literal["billing", "bug", "question"]
    refund: bool


def order_status(order_id: str) -> dict:
    """Look up an order."""
    return {"order_id": order_id, "status": "charged twice"}


triager = Agent(
    "triage",
    instructions="Triage the support ticket. Look up the order first.",
    tools=[order_status],
    output_type=Triage,  # the model's answer is validated against this
    output_key="triage",  # where a workflow keeps the answer
)

result = triager.run_sync("Order A-100 was charged twice.", model=model)
print(result.output)  # category='billing' refund=True
```

Put the same agent in a workflow and every step of the run is written to a journal in
your database. The run survives a crash, and here it waits for a person to approve the
refund, for days if need be, without holding a process:

```python
import asyncio
from typing import Any

from honeyguide.core import END, START, Context, Graph
from honeyguide.runtime import Runtime


class Ticket(BaseModel):
    text: str
    triage: dict[str, Any] | None = None
    refunded: bool = False


async def refund(ctx: Context, state: Ticket) -> dict[str, Any]:
    if not (state.triage and state.triage["refund"]):
        return {}
    # The run pauses until a person decides. No worker is held while it waits.
    decision = await ctx.wait_signal("approval", timeout=7 * 86_400)
    return {"refunded": bool(decision and decision["approved"])}


async def main() -> None:
    graph = Graph("support", Ticket)
    graph.add_node(triager)
    graph.add_node("refund", refund)
    graph.add_edge(START, "triage")
    graph.add_edge("triage", "refund")
    graph.add_edge("refund", END)

    # The journal is a SQLite file, honeyguide.db, set up on first use. No server needed.
    runtime = await Runtime.open(model=model)
    runtime.register(graph)

    ticket = {"text": "Order A-100 was charged twice."}
    run = await runtime.run("support", ticket)
    print(run.status.value)  # waiting

    await runtime.signal(run.run_id, "approval", {"approved": True})
    run = await runtime.drive(run.run_id)
    print(run.status.value, run.result["refunded"])  # completed True

    await runtime.close()


asyncio.run(main())
```

## See it survive a crash

[![A worker is killed with kill -9 in the middle of a refund, and a second worker finishes the run](docs/assets/crash-demo.gif)](examples/crash-demo/)

A support agent refunds a duplicate charge through a payments API. Its worker is killed
with `kill -9` after the payments API made the refund and before the answer came back. A
second worker takes the run over from the journal. It does not call the model again, and
it asks the payments API whether the refund exists instead of sending it a second time.
The demo is one file and needs no clone, no database server and no API key:

```bash
pip install honeyguide
curl -O https://raw.githubusercontent.com/agncrow/honeyguide/main/examples/crash-demo/crash_demo.py
python crash_demo.py
```

## Try it

```bash
git clone https://github.com/agncrow/honeyguide.git
cd honeyguide
uv sync
uv run python examples/quickstart/first_agent.py
uv run python examples/quickstart/crash_and_resume.py
uv run python -m lead_assignment
```

The first script runs the smallest agent. The second kills a worker in the middle of a
run and lets another worker finish it. The third is the reference application: it assigns
five sales leads in a simulated CRM with all five areas at work, and the writes for the
lead whose text carries planted instructions wait for a person. None of them needs an API
key. The [examples](https://agncrow.github.io/honeyguide/examples/) cover every area.

## Where Honeyguide fits

Honeyguide is a complete agent framework. You write your agents directly against it, and
you do not need LangChain or LangGraph underneath. It sits at the same layer as LangGraph,
Pydantic AI and the OpenAI Agents SDK, and covers more of what a production agent needs:

| What a production agent needs | A typical stack today | In Honeyguide |
|---|---|---|
| Multi-agent orchestration that survives crashes and restarts | An agent framework such as LangGraph, plus a durable execution engine such as Temporal | `honeyguide-core` and `honeyguide-runtime` |
| Safe writes to live systems | Custom code, written again by each team | `honeyguide-actions` |
| Evaluation, regression tests and trace debugging | A separate service such as LangSmith | `honeyguide-evals` |
| Memory and retrieval | A vector database and glue code | `honeyguide-context` |
| Model routing across providers | A gateway such as LiteLLM | `honeyguide-routing` |

Every part records into the same journal in your database, so one record of a run is its
durability log, its audit trail, its trace and its evaluation case. Honeyguide needs no
service to start, because a SQLite file holds the journal. In production, Postgres is the
only service it requires.

It is aimed at agents that change real business systems, such as a CRM, a billing system
or a ticketing system, where a duplicated or wrong write has a cost. If you already use
another framework, the write-back and evaluation packages can run next to it, and any
agent or app that calls tools over MCP can put its writes behind policy and approval with
the [governed MCP proxy](https://agncrow.github.io/honeyguide/guides/mcp/). Adapters for
LangGraph, Pydantic AI and the OpenAI Agents SDK are planned and are not in this release.

## Getting help

- **Questions, bug reports and feature requests:** open a
  [GitHub issue](https://github.com/agncrow/honeyguide/issues/new/choose).
- **Security problems:** report them privately, as [SECURITY.md](SECURITY.md) describes.
- **Pull requests:** outside pull requests are not accepted at this time.
  [CONTRIBUTING.md](CONTRIBUTING.md) says how to ask for access.

## Licence

Honeyguide is licensed under either of the MIT licence ([LICENSE-MIT](LICENSE-MIT)) or the
Apache licence, version 2.0 ([LICENSE-APACHE](LICENSE-APACHE)), at your option.
