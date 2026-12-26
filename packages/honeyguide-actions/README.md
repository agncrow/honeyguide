<p align="center"><img src="https://raw.githubusercontent.com/agncrow/honeyguide/main/assets/honeyguide.svg" width="96" alt="Honeyguide"></p>

# honeyguide-actions

Safe actions for AI agents: the one path from an agent's decision to a change in a live
system, such as a CRM, a billing system or a ticketing system. An agent proposes a typed
action. The action plane checks it, works out the exact change, asks policy, gets a
person's approval when policy wants one, writes with an idempotency key or a version
check, reads the record back, and keeps a ledger of every stage.

- **Typed actions**: a Pydantic model for the parameters, an allowlist of the fields an
  action may change, a risk class, and business rules that read the live record.
- **The exact change**: every proposal is validated and previewed as a field-level diff
  before anything is written.
- **Policy**: rules in Python, Open Policy Agent or Cedar, with a conservative default.
  Policy sees the change, the risk, how much was changed recently and where the data
  behind the proposal came from. Policy engines fail closed.
- **Approval of one exact change**: quorums, delegation, batches and timeouts. An approval
  does not carry over to a record that changed in the meantime, and a run that waits for
  one holds no worker.
- **Writing once**: a ledger with one row per action, idempotency keys, conditional
  writes, read-back, and reconciliation of a write whose outcome is unknown. A worker
  that dies during a write does not cause a second write. What holds for a worker that
  only stalls depends on what the target system offers, as the
  [reliability guarantees](https://agncrow.github.io/honeyguide/architecture/guarantees/)
  explain.
- **Guards**: kill switches by tenant, connector, workflow and action, caps on how many
  records a tenant, a workflow or a run may change, a rate limit, a circuit breaker per
  connector, and shadow mode.
- **Connectors**: a simulated CRM for development and tests, a Salesforce connector, and a
  small interface for your own systems.
- **With or without Honeyguide workflows**: propose from a workflow node, let an agent
  propose as a tool call, or call the plane from any code. `SafeActions` puts plain
  functions and LangChain tools behind the plane, for an agent built on LangGraph,
  LangChain or no framework at all.

## Install

```bash
pip install honeyguide-actions
pip install "honeyguide-actions[cedar]"     # with the Cedar policy engine
pip install "honeyguide-actions[postgres]"  # with the Postgres driver
pip install "honeyguide-actions[langchain]" # with LangChain, for LangChain and LangGraph tools
```

Most projects install [`honeyguide`](https://pypi.org/project/honeyguide/), which brings
every Honeyguide package and the `honeyguide` command, including `honeyguide approvals`.

## A quick look

An action declared once, then proposed from plain code. The simulated CRM keeps its data
in the same SQLite database as the ledger, so this needs no server and no API key:

```python
import asyncio

from pydantic import BaseModel

from honeyguide.actions import ActionPlane, ActionRegistry, Check, SimulatedCrm, Write
from honeyguide.core import Scope
from honeyguide.core.db import connect

actions = ActionRegistry()


class AssignOwner(BaseModel):
    lead_id: str
    owner_id: str


@actions.action(
    "lead.assign_owner", connector="crm", object_type="Lead", fields=["OwnerId"], risk="medium"
)
def assign_owner(p: AssignOwner) -> Write:
    """Assign the lead to a sales rep."""
    return Write.update(p.lead_id, {"OwnerId": p.owner_id})


@assign_owner.invariant
async def owner_is_active(check: Check[AssignOwner]) -> str | None:
    owner = await check.read("User", check.params.owner_id)
    if owner is None or not owner.get("IsActive"):
        return "the new owner must be an active user"
    return None


async def main() -> None:
    db = connect("sqlite://")
    await db.open()
    crm = SimulatedCrm(db)  # stands in for your CRM; any connector works here
    plane = ActionPlane(db, registry=actions, connectors={"crm": crm})
    await plane.migrate()
    await crm.migrate()
    await crm.seed("acme", "User", "u1", {"Name": "Ada", "IsActive": True})
    await crm.seed("acme", "Lead", "L1", {"Company": "Initech", "OwnerId": None})

    scope = Scope.system("acme")
    for attempt in range(2):  # the same key twice is one action and one write
        result = await plane.propose(
            "lead.assign_owner",
            {"lead_id": "L1", "owner_id": "u1"},
            scope=scope,
            idempotency_key="assign:L1",
            rationale="Next in the round robin for EMEA.",
        )
        print(result.status.value)  # succeeded, both times

    (action,) = await plane.list_actions(scope=scope)
    print(action.diff.describe() if action.diff else None)
    # update Lead/L1 (OwnerId: None -> 'u1')
    history = await plane.history(action.action_id)
    print(" -> ".join(event.stage for event in history))
    # proposed -> validated -> previewed -> decided -> ready -> reserved
    # -> executing -> written -> verified
    print(await crm.write_count("acme"))  # 1

    await db.close()


asyncio.run(main())
```

In a workflow, a node proposes with `await ctx.propose(...)`, and the run supplies the
scope and the idempotency key. When policy asks for a person, the run pauses until
someone decides, and no worker is held while it waits.

## Learn more

- [Safe actions](https://agncrow.github.io/honeyguide/guides/write-back/)
- [Use with LangGraph and LangChain](https://agncrow.github.io/honeyguide/guides/langgraph/)
- [Tutorial: safe actions](https://agncrow.github.io/honeyguide/tutorials/safe-actions/)
- [Examples: approval, untrusted text, crashes during a write](https://agncrow.github.io/honeyguide/examples/write-back/)
- [Reliability guarantees](https://agncrow.github.io/honeyguide/architecture/guarantees/)
- [Security model](https://agncrow.github.io/honeyguide/architecture/security/)
- [API reference](https://agncrow.github.io/honeyguide/reference/actions/)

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
