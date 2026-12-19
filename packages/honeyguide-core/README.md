<p align="center"><img src="https://raw.githubusercontent.com/agncrow/honeyguide/main/assets/honeyguide.svg" width="96" alt="Honeyguide"></p>

# honeyguide-core

The building blocks of [Honeyguide](https://pypi.org/project/honeyguide/): typed state,
graphs, agents, tools, steps and handoffs, the trust labels that follow data through a
run, and the contracts the other Honeyguide packages implement. Everything an application
imports to define agents and workflows lives here. The other packages run them.

- **Graphs**: functions, agents and subgraphs as nodes, edges, joins, conditional routing,
  routing from inside a node, fan-out over a list, and ready-made sequential, parallel
  and supervisor shapes.
- **Typed state**: a Pydantic model per workflow, with reducers that say how updates from
  parallel branches combine.
- **Agents**: a bounded model loop with validated tool calls, typed answers, versioned
  prompts, and budgets for iterations, time, tokens, cost and tool calls. A tool can be a
  plain function.
- **Typed handoffs**: one agent passes work to another as a validated message. The
  message cannot carry the tenant or the user the run acts for: the runtime attaches both.
- **Steps**: units of work whose results the runtime writes to the journal, with retries
  and backoff for transient failures.
- **Trust labels**: every piece of data that enters a model's context carries a label,
  and the label follows the data through the state into every proposed write.
- **Contracts**: the model gateway, connectors to systems of record, memory, the action
  gateway and the trace format, so each part can be replaced or tested on its own.
- **Storage**: one database layer for Postgres and SQLite that every package shares.
- **Testing**: a scripted model that answers the way a real one would, so tests need no
  key and no network.

## Install

```bash
pip install honeyguide-core
```

Every other Honeyguide package depends on this one. Most projects install
[`honeyguide`](https://pypi.org/project/honeyguide/), which brings all of them and the
`honeyguide` command.

## A quick look

A workflow is a definition: typed state, nodes and the edges between them. An agent is
a node like any other.

```python
from typing import Annotated, Any, Literal

from pydantic import BaseModel

from honeyguide.core import END, START, Agent, Context, Graph, append


class Ticket(BaseModel):
    text: str
    triage: dict[str, Any] | None = None
    log: Annotated[list[str], append] = []  # updates are appended, not replaced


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
    output_key="triage",  # where the workflow keeps the answer
)


async def note(ctx: Context, state: Ticket) -> dict[str, Any]:
    category = state.triage["category"] if state.triage else "unknown"
    return {"log": [f"triaged as {category}"]}


graph = Graph("support", Ticket)
graph.add_node(triager)
graph.add_node("note", note)
graph.add_edge(START, "triage")
graph.add_edge("triage", "note")
graph.add_edge("note", END)
graph.compile()  # checks the graph: every node reachable, every edge to a known node
```

[`honeyguide-runtime`](https://pypi.org/project/honeyguide-runtime/) runs the graph
durably, with a journal in your database. The
[first agent](https://agncrow.github.io/honeyguide/getting-started/first-agent/) page runs
the agent on its own, with a scripted model or a real one.

## Learn more

- [Core concepts](https://agncrow.github.io/honeyguide/getting-started/concepts/)
- [Agents and tools](https://agncrow.github.io/honeyguide/guides/agents/)
- [Durable workflows](https://agncrow.github.io/honeyguide/guides/workflows/)
- [Tutorial: a multi-agent workflow](https://agncrow.github.io/honeyguide/tutorials/multi-agent/)
- [Testing without a model](https://agncrow.github.io/honeyguide/guides/testing/)
- [API reference](https://agncrow.github.io/honeyguide/reference/core/)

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
