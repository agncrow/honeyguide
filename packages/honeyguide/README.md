<p align="center"><img src="https://raw.githubusercontent.com/agncrow/honeyguide/main/assets/honeyguide.svg" width="128" alt="Honeyguide"></p>

# Honeyguide

Your agent refunds a customer. Its worker dies before the payment API's answer comes back,
the retry refunds the customer a second time, and nobody approved either refund.
Honeyguide stops that: a person approves the exact change, the change is made once, and
every step is on record.

Honeyguide is an open-source Python framework for AI agents you can trust with live
systems. Put the tools of the agent you have behind it, in LangGraph or in plain Python,
or build the whole agent on it: durable workflows, safe actions, memory, evaluation and
model routing, on one journal.

[Documentation](https://agncrow.github.io/honeyguide/) ·
[Getting started](https://agncrow.github.io/honeyguide/getting-started/) ·
[Examples](https://agncrow.github.io/honeyguide/examples/) ·
[Status](https://agncrow.github.io/honeyguide/status/) ·
[Source code](https://github.com/agncrow/honeyguide) ·
[Changelog](https://agncrow.github.io/honeyguide/project/changelog/)

Version 0.3.0 is an early release. The
[status page](https://agncrow.github.io/honeyguide/status/) says what is available, what
is not, and the known limits.

## Install

```bash
pip install honeyguide               # every package and the honeyguide command
pip install "honeyguide[langchain]"  # with LangChain, for LangChain and LangGraph tools
pip install "honeyguide[postgres]"   # with the Postgres driver
pip install "honeyguide[anthropic]"  # with the Claude SDK
pip install "honeyguide[all]"        # with all of the above and Cedar
```

Honeyguide needs Python 3.11 or newer. A SQLite file is enough to develop and to run the
examples; Postgres is the database for production.

## Put a tool behind Honeyguide

Wrap the function that changes things. Each call becomes an action: policy decides
whether a person has to approve it, the person approves that exact call, the call is
made once, and the ledger keeps who asked, who approved and what the call answered. With
no database named, the ledger is a SQLite file, `honeyguide.db`; in production, give
`SafeActions` a Postgres URL.

```python
from honeyguide.actions import SafeActions

safe = SafeActions("sqlite://")  # the ledger, in memory for this example
refunds = []


@safe.tool(risk="high")  # a person approves every call
def refund(order_id: str, amount_cents: int) -> dict:
    """Refund part of an order to the customer's card."""
    refunds.append(order_id)  # call your payments API here
    return {"refund_id": f"R-{len(refunds)}", "order_id": order_id}


result = refund("A-100", 4250)
print(result.status)  # awaiting_approval: nothing was refunded yet

safe.approve(result.approval_id, by="dana")  # as the approvals page, Slack or the CLI would
print(refund("A-100", 4250).output)  # {'refund_id': 'R-1', 'order_id': 'A-100'}
print(refund("A-100", 4250).output, len(refunds))  # the same refund, and still 1 refund
```

## In a LangGraph agent

`safe.tool` also takes a LangChain tool, and gives back one with the same name and
arguments for LangChain's `create_agent` or any LangGraph graph. With `interrupt=True`
the graph pauses until a person decides. When LangGraph runs the tool again, after an
interrupt or a crash, a call that was made answers as it did the first time instead of
being made twice.

```python
from langchain.agents import create_agent
from langchain_core.tools import tool
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.types import Command

model = "anthropic:claude-opus-5-5"  # needs langchain-anthropic and ANTHROPIC_API_KEY


@tool
def refund_order(order_id: str, amount_cents: int) -> dict:
    """Refund part of an order to the customer's card."""
    refunds.append(order_id)  # call your payments API here
    return {"refund_id": f"R-{len(refunds)}", "order_id": order_id}


agent = create_agent(model, tools=[safe.tool(refund_order, interrupt=True)], checkpointer=InMemorySaver())
config = {"configurable": {"thread_id": "ticket-4711"}}

state = agent.invoke({"messages": [{"role": "user", "content": "Refund 19.99 on order B-7."}]}, config)
request = state["__interrupt__"][0].value  # the graph paused: the refund waits for a person
safe.approve(request["approval_id"], by="dana")
state = agent.invoke(Command(resume=True), config)  # the refund is made, once
print(len(refunds))  # 2: A-100 and B-7
```

[`examples/langgraph/kill_and_resume.py`](https://github.com/agncrow/honeyguide/blob/main/examples/langgraph/kill_and_resume.py)
kills such an agent with `kill -9` in the middle of a refund and resumes it from
LangGraph's checkpoint: with the tool as most tools are written, the customer is refunded
twice, and behind Honeyguide once.
[Use with LangGraph](https://agncrow.github.io/honeyguide/guides/langgraph/) covers the
rest: a call that answers that it waits instead of pausing the graph, recovery after a
crash with an idempotency key or a lookup, and whom a call acts for.

## Build the whole agent on Honeyguide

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

The [first agent](https://agncrow.github.io/honeyguide/getting-started/first-agent/)
page shows the same agent with a scripted model that needs no key, and with OpenAI or a
model on your own machine.

## What is in it

This package installs all of Honeyguide and the `honeyguide` command. Each area is also a
package of its own, so a project can depend on only the parts it uses:

| Package | What it does |
|---|---|
| [`honeyguide-core`](https://pypi.org/project/honeyguide-core/) | **Orchestration.** Graphs of agents and functions, typed state, tools, typed handoffs and trust labels on data |
| [`honeyguide-runtime`](https://pypi.org/project/honeyguide-runtime/) | **Durable execution.** A journal in Postgres or SQLite, resume after a worker dies, timers, signals, schedules and versions |
| [`honeyguide-actions`](https://pypi.org/project/honeyguide-actions/) | **Safe actions.** Policy, approval of the exact change, an idempotent ledger, conditional writes, read-back and reconciliation |
| [`honeyguide-context`](https://pypi.org/project/honeyguide-context/) | **Memory and retrieval.** Keyword and vector search filtered by tenant and access list, governed memory writes |
| [`honeyguide-routing`](https://pypi.org/project/honeyguide-routing/) | **Model routing.** One interface over Claude, OpenAI-compatible servers and your own adapters, with fallback, budgets and caches |
| [`honeyguide-evals`](https://pypi.org/project/honeyguide-evals/) | **Evaluation.** Repeated runs with confidence intervals, a gate for CI, recorded runs as cases, replay and trace pages |
| `honeyguide` | **Operations.** The command line: workers, runs, signals, approvals, kill switches, traces, replay and eval gates |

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
or a ticketing system, where a duplicated or wrong write has a cost. If you already have an
agent, keep it: `SafeActions` puts its tools behind policy, approval and the ledger, both
LangChain and LangGraph tools and plain Python functions. The evaluation package runs next
to it too, and any agent or app that calls tools over MCP can put its writes behind policy
and approval with the [governed MCP proxy](https://agncrow.github.io/honeyguide/guides/mcp/).
Drop-ins for the tools of Pydantic AI and the OpenAI Agents SDK are planned.

## Learn more

- [Documentation](https://agncrow.github.io/honeyguide/)
- [Five-minute quickstart](https://agncrow.github.io/honeyguide/getting-started/quickstart/)
- [Tutorials](https://agncrow.github.io/honeyguide/tutorials/)
- [Examples](https://agncrow.github.io/honeyguide/examples/)
- [Architecture and reliability guarantees](https://agncrow.github.io/honeyguide/architecture/)
- [Source code](https://github.com/agncrow/honeyguide)
- [Changelog](https://agncrow.github.io/honeyguide/project/changelog/)

## Getting help

- **Questions, bug reports and feature requests:** open a
  [GitHub issue](https://github.com/agncrow/honeyguide/issues/new/choose).
- **Security problems:** report them privately, as the
  [security policy](https://github.com/agncrow/honeyguide/security/policy) describes.

## Licence

Licensed under either of the MIT licence
([LICENSE-MIT](https://github.com/agncrow/honeyguide/blob/main/LICENSE-MIT)) or the Apache
licence, version 2.0
([LICENSE-APACHE](https://github.com/agncrow/honeyguide/blob/main/LICENSE-APACHE)), at your
option.
