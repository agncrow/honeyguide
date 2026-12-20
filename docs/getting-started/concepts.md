# Core concepts

**Goal:** the vocabulary the rest of the documentation uses.
**Target time:** 5 minutes.

<figure class="hg-diagram">
--8<-- "docs/assets/diagrams/concepts.svg"
<figcaption>A workflow is made of nodes. Everything a node does is a call through the context, and every call is written to the run's journal. That one record serves four purposes.</figcaption>
</figure>

## The workflow

Workflow
:   A graph of nodes over a typed state, registered with the runtime under a name and a
    version. `Graph(name, State)` builds one, and `sequential` builds a pipeline in one
    call.

State
:   A pydantic model that every node of the workflow reads. A node returns only the
    fields it changes. A reducer such as `append` says how an update is combined with
    what is there.

Node
:   A function that takes the context and the state, or an agent: an `async def`, or a
    plain function that runs in a worker thread. It returns an update of the state, a
    `Command` that says where to go next, `Stop` or `Escalate`.

Edge
:   Says which node runs next: a plain edge, a conditional edge that reads the state, or
    a join that waits for several nodes.

Parallel execution cycle
:   The nodes that are ready at the same time run side by side, in what the code and
    the journal call a *superstep*. When all of them have finished, their updates are
    merged into the state and committed together as a checkpoint. A graph is bounded by
    `max_supersteps`, 200 by default.

## What a node does

Context
:   The `ctx` that a node gets. It is the node's only way to the outside world: models,
    tools, steps, memory, actions, the clock, timers and signals all go through it.

Call
:   One effect through the context. Calls are numbered in the order they started and
    journaled with their input and their result. After a crash, a call that had
    completed is answered from the journal instead of being made again.

Step
:   A function marked with `@step`, async or plain: a unit of work whose result is journaled
    before the run moves on. A step runs at least once, so make it idempotent.

Agent
:   A node that executes a bounded loop of model calls and tool calls. In each turn the
    model calls a tool, hands the work to another agent, proposes an action, or gives
    its answer, which is validated against the agent's output type.

Tool
:   A function that an agent's model may call, async or plain, with or without `@tool`.
    The runtime checks the arguments before the function runs.

Handoff
:   A typed message with which one agent passes the work to another. The runtime
    validates it. It cannot carry the tenant or the user: the runtime attaches those.

Action
:   A typed proposal to change a record in another system, such as a CRM. The action
    plane validates it, works out the exact change, asks policy, waits for a person when
    policy says so, writes, and reads the record back. Every stage goes into the action
    ledger.

Safe actions, governed writes and write-back
:   *Write-back* is what an agent does when it writes its results into a system of
    record. In Honeyguide, write-back goes through *actions*, and *safe actions* is the
    name of that area of the framework and of its [guide](../guides/write-back.md). A
    *governed write* is one write that went through the action plane, as opposed to a
    write a tool or a step makes on its own, which nothing checks.

Connector
:   The adapter between Honeyguide and a system of record. The simulated CRM and a
    Salesforce connector ship with the package, and you can write your own.

Memory
:   Documents in the same database as the journal. A retrieval returns passages, each
    with its source and its trust label.

## Running

Runtime
:   Executes workflows on a database: `Runtime.open()`, which keeps runs in the SQLite
    file `honeyguide.db` and sets it up unless given another database, then `register`,
    `start` or `run`, `signal` and `trace`.

Run
:   One execution of a workflow, with an input, a scope and a status. The
    [execution lifecycle](../architecture/lifecycle.md) shows the statuses.

Worker
:   A process that claims runs from the database and executes them. It holds a lease on
    each run and renews it. When a worker dies, its runs are taken over by another worker
    once the lease has expired, after 30 seconds by default.

Pause and resume
:   A run that waits for a signal or an approval, or for a timer of more than about two
    seconds, pauses: its state is already in the journal, its status becomes `waiting`,
    and no worker is held. The journal records the pause as `run.parked`. The run
    resumes when the wait is over, on whichever worker is free.

Signal
:   A named message for a run, such as a person's answer, delivered with
    `runtime.signal` from any process that reaches the database.

Execution identity and tenant scope
:   A `Scope`: the tenant a run belongs to and the principal it acts for. Every call
    carries it. Policy, access to memory, budgets and the limits of a tenant are decided
    on it. A run started without one belongs to the tenant `default`.

Budget
:   Limits on iterations, time, tokens, cost, tool calls and model calls, for an agent or
    for a whole run. A run that reaches a limit ends as `stopped` or `escalated`, never in
    an endless loop.

Trust label
:   How far a value can be trusted: `external` (written outside the tenant, assume an
    attacker), `user`, `tenant_verified` or `system`. Text from outside marks what it
    touches, and policy sees that mark when an action is proposed.

## Records

Journal
:   The ordered, append-only record of every event of a run. It is what a run resumes
    from, and it is also the audit trail, the trace and the evaluation case.

Checkpoint
:   The state after a parallel execution cycle, from which a run continues.

Trace
:   The header of a run together with its journal, as one object or one JSON file. It is
    what the trace commands show and what an eval case can be made from.

Replay
:   Running a recorded run again on today's code, with every call answered from the
    recording. It shows where the code now does something else.

## Evaluation and routing

Eval suite
:   A set of cases, each an input with checks that say what a good answer is. Every case
    is attempted several times, and the result is a pass rate with a confidence interval.

Baseline and gate
:   A baseline is an accepted result, kept in the repository. The gate refuses a later
    result in which a case got worse by more than chance explains.

Router and catalog
:   The router is the model gateway for real models. It chooses a model for each call
    from a catalog that you own, and falls back to another model when a provider fails.

## Next

- [Crash recovery](../tutorials/crash-recovery.md) shows the journal at work.
- [Architecture](../architecture/index.md) shows how the parts fit together, and
  [Execution journal](../architecture/journal.md) the record at its centre.
- [A learning path](../tutorials/index.md#a-learning-path) puts every page in order.
