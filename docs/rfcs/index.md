# RFCs

An RFC is a short document that fixes a contract: a record format or an interface that
other code, other teams or stored data depend on. The guides explain how to use
Honeyguide. An RFC says what may be relied on, and what a change costs.

| RFC | Contract | Version | Status |
|---|---|---|---|
| [0001](0001-action-contract.md) | The action contract: proposal, diff, result and ledger states | `honeyguide.action/v1` | Accepted |
| [0002](0002-handoff-contract.md) | The handoff contract: typed messages between agents | one per handoff type | Accepted |
| [0003](0003-workflow-state.md) | The workflow state contract: state, reducers and checkpoints | one per workflow | Accepted |
| [0004](0004-trace-record.md) | The trace record: run header and journal events | `honeyguide.trace/v1` | Accepted |
| [0005](0005-evaluation-records.md) | The evaluation records: suite file, result and baseline | `honeyguide.eval-result/v1`, `honeyguide.eval-baseline/v1` | Accepted |

## Status

| Status | Meaning |
|---|---|
| Draft | Proposed. Not implemented, or not completely. |
| Accepted | Implemented on `main` and covered by tests. |
| Superseded | Replaced by a later RFC, which is named at the top. |

The five RFCs above describe what the code on `main` does today. The example records in
them are files in `docs/rfcs/examples`. The test suite validates each one against the
model it illustrates, and checks the lists of statuses, states, event types, keys and
fields in the RFCs against the code, so an RFC cannot drift from the implementation
without a failing test. The example evaluation result is compared with a fresh run of
the example suite each time the tests run.

## Stability

Before the first release, 0.1.0, any of these contracts may still change. From 0.1.0 on,
these rules hold for every versioned record:

1. A record names its schema version. A reader rejects a version it does not know.
2. Within a version, a field can be added if it has a default. A field is never removed,
   renamed, or given another type or meaning. That takes a new version.
3. A newer Honeyguide reads every record an older one wrote under the same version. The
   reverse is not promised. The models forbid unknown fields, so an older reader rejects
   a record that carries a field it does not know.
4. Journal event payloads are open. A reader ignores event types and payload keys it
   does not know.

## Changing a contract

A change to one of these contracts changes its RFC in the same commit as the code and
the tests. A contract that is new gets a new RFC with the next number.
