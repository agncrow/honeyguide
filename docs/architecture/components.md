# Component interactions

The [system overview](index.md#the-components) lists what each package does. This page
shows how they work together: who depends on whom, how an application connects them,
and what each one does during one run of the
[reference application](../examples/lead-assignment.md).

## Who depends on whom

Every package depends on `honeyguide-core`, which holds the records and the interfaces
they share: the scope of a run, the trust label of a value, the action contract, the
model gateway, the connector and the memory contracts. Apart from core, only
`honeyguide-evals` depends on another package, the runtime, because it runs workflows as
the targets of a suite.

| Package | Depends on | Reached by the runtime through |
|---|---|---|
| `honeyguide-core` | Nothing of Honeyguide | |
| `honeyguide-runtime` | core | |
| `honeyguide-actions` | core | The `actions=` argument: proposals go to the action plane, and the plane wakes a paused run when an approval arrives |
| `honeyguide-context` | core | The `memory=` argument: retrievals and memory writes |
| `honeyguide-routing` | core | The `model=` argument: the router is the model gateway |
| `honeyguide-evals` | core, runtime | Nothing: it calls the runtime, as an application does |
| `honeyguide` | all of the above | The command line |

So the runtime never imports the action plane, memory or the router. It calls the
interfaces from core, and an application decides what stands behind them: the real
router or a scripted model, the action plane with the simulated CRM or with Salesforce.
That is also what makes each part replaceable in a test.

## How an application connects them

The reference application builds every part on one database and hands them to the
runtime:

```python title="examples/lead-assignment/src/lead_assignment/app.py"
--8<-- "examples/lead-assignment/src/lead_assignment/app.py:wiring"
```

`plane.connect(runtime)` is the one link in the other direction: when a person approves
a change, the plane sends the waiting run a signal, and the run resumes.

## One run, step by step

This is the run on the page [A run of the reference application](../reports/lead-assignment-run.html):
a new lead whose web form carries planted instructions. Its journal has 73 entries in
three attempts, because the run paused twice for an approval.

| # | Node | What happens | Package | Written |
|---|---|---|---|---|
| 1 | | The application starts the run with the lead's input and its tenant. | runtime | A row in `hg_runs`, `run.created` |
| 2 | | A worker claims the run and takes its lease. | runtime | `run.started` |
| 3 | `qualifier` | The agent's context retrieves what memory knows about the company, filtered by tenant and user, with each passage's source and trust label. | context | A `retrieve` call |
| 4 | `qualifier` | The agent asks a model. The router picks the small model, which meets the quality the routing policy asks for the task type `lead_qualification`, records the spend, and the run keeps that model for the task type. | routing, runtime | A `model` call, `pin.set`, a row in `hg_routing_spend` |
| 5 | `qualifier` | The model asks for the tool `company_profile`; its arguments are checked and it runs. A second model call hands the lead on with a typed handoff. | core, runtime | A `tool` call and a `model` call |
| 6 | `shortlist` | The node proposes `lead.set_qualification`. The action plane validates it, reads the record and asks policy. The data behind it was flagged as a suspected prompt injection, so policy asks a person, and the run pauses without holding a worker. | actions, runtime | `action.stage` entries, an approval request, `run.parked` |
| 7 | `shortlist` | Dana, the approver in this scenario, approves that exact change. The plane signals the run, a worker resumes it in a new attempt, and the change is written and read back. | actions, runtime | `run.started`, the rest of the stages, the call's result |
| 8 | `shortlist` | Look-ups read the lead and the candidate owners from the CRM through its connector. | runtime | `lookup` and `query` calls |
| 9 | `assigner` | Memory again, then the large model, the one that meets the quality the policy asks for `lead_assignment`, proposes `lead.assign_owner`. | context, routing | `retrieve` and `model` calls |
| 10 | `assigner` | The same as for the first write: policy asks a person, the run pauses, Dana approves, and the change is written once and verified. | actions, runtime | `run.parked`, `run.started`, the stages |
| 11 | `wrap_up` | A look-up confirms the owner, and the run completes. | runtime | `run.completed` |

Every row of the last column is in the run's journal or tied to it. That one record is
what the trace page shows, what an auditor reads, and what
[evaluation](../guides/evals.md) turns into a case: `honeyguide-evals` runs the same
workflow on its cases, or replays the recording, and scores what came out.

## Where the boundaries are

- **A node reaches the outside world only through its context.** Models, tools, actions,
  memory, look-ups, the clock and waits are calls, and the runtime journals each one.
  That boundary is what makes a run resumable and replayable.
- **Only the action plane writes to a system of record.** An agent proposes; the plane
  decides and writes. Tools and look-ups read.
- **Only the router talks to model providers.** A node or agent asks the gateway, and
  the router owns the catalog, the keys, the fallbacks and the spend.
- **Memory decides access, not the caller.** A retrieval is filtered by the run's tenant
  and user inside the memory store, and on Postgres by row-level security as well.

[Execution journal](journal.md) describes the record they all write to, and
[Security model](security.md) the identities and trust labels that cross these
boundaries.
