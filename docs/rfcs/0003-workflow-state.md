# RFC 0003: The workflow state contract

| | |
|---|---|
| Status | Accepted |
| Schema version | One per workflow: the workflow's `version` |
| Code | `honeyguide.core.state`, `honeyguide.core.graph`, `honeyguide.runtime.store` |
| Guide | [Durable workflows](../guides/workflows.md) |

## Summary

A workflow has one typed state. Nodes read it and return partial updates, the runtime
merges the updates and stores the result as a checkpoint. This RFC fixes what the state
may be, how updates are merged, what a checkpoint holds, and what happens to stored
state when the workflow's code changes.

## Why this needs a contract

The state is the only thing that survives between two steps of a run. It is written by
one process and read by another, sometimes weeks later and sometimes by newer code. If
two nodes that ran in parallel wrote the same field, somebody has to decide what the
field holds afterwards, and it must not depend on which node finished first.

## The state model

The state of a workflow is a pydantic model, given to `Graph(name, StateModel)`.

Rules:

1. The state is stored as JSON. Everything in it must survive a round trip through
   JSON. The stored form is the model's JSON dump.
2. The input of a run is validated against the state model when the run is started. An
   unknown field or a wrong type refuses the start.
3. The state after every step must validate against the model. A step whose merged
   updates do not validate fails the run. Nothing invalid is stored.
4. A run that completes, stops or escalates has its final state as its result. A run
   that fails has an error instead.

## Updates

A node returns `None`, a dict or a model with the fields it wants to change, or one of
`Command`, `Stop` and `Escalate`, which carry an update and say where the run goes next.
Returning anything else fails the node.

Rules:

1. A node returns only the fields it changes. It never returns the whole state.
2. Writing a field the state model does not declare fails the node.
3. A node does not see the updates of nodes that run in the same step. Every node visit
   of a step reads the state as the previous step committed it.

## Merging

The node visits that are due at the same time form one *step*. They run in parallel, and
their updates are merged when the step commits.

A field may declare a *reducer* with `Annotated`. The reducer combines the field's
current value with each update, in the order of the visits within the step, which is
fixed and does not depend on timing.

| Reducer | Result |
|---|---|
| `append` | The current list followed by the new items. |
| `union` | Like `append`, without duplicates, in first-seen order. |
| `add` | The sum. |
| `merge_dict` | The current dict updated with the new one. Later keys win. |
| `keep_last` | The last value written, in visit order. |

Rules:

1. A field without a reducer takes the value a visit writes.
2. If two visits of one step write different values to a field that has no reducer, the
   run fails with `ConcurrentUpdateError`. The runtime never picks a winner. Two visits
   that write the same value are not a conflict.
3. A reducer works on JSON values, and must give the same result for the same inputs.

## The checkpoint

When a step commits, the runtime stores a checkpoint and appends the
`superstep.committed` event to the journal in one transaction. A run resumes from its
last checkpoint.

```json
--8<-- "docs/rfcs/examples/checkpoint.json"
```

| Field | Meaning |
|---|---|
| `seq` | The journal sequence number of the commit. Later events belong to the step in flight. |
| `superstep` | The number of the next step. |
| `state` | The state as of the commit. |
| `tasks` | The node visits that are due next. Each has a visit id, the node, the node it came from and, if it was sent one, its handoff envelope. |
| `joins` | For nodes that wait for several branches: the branches that have arrived. |
| `taint` | For each state field, the labels of the data that influenced it. |
| `usage` | What the run had spent at the commit. |

A visit id such as `1.0:assign` reads as step 1, task 0, node `assign`. Inside a
subgraph the ids are joined with `/`. Visit ids do not depend on timing, and they stay
the same when a run is retried.

Rules:

1. The work of a step becomes part of the state only at the commit. If a worker dies in
   the middle of a step, the next worker starts that step again from the checkpoint,
   and the journal answers every call the first worker had completed.
2. Provenance is tracked for each state field. A node visit starts with the labels of
   the whole state and of its handoff, because a node may read any field. A field
   without a reducer takes the labels of the visit that wrote it. A field with a
   reducer adds them to the labels it had.
3. A graph has a limit on the number of steps, `max_supersteps`, 200 by default. A run
   that reaches it ends as `stopped`.

## Versions

A workflow has a `version`, a string given to `Graph(..., version=...)`. The state model
belongs to that version.

Rules:

1. A run is pinned to the version it started with. New code does not change the path or
   the state model of a run that has begun.
2. A change to the state model, to the nodes or to the edges needs a new version while
   runs of the old version are still in flight. The runtime stores a hash of each
   version's code, and reports a version whose code changed without a new number.
3. A queued or parked run moves to another version only through `migrate_run`. It
   converts the state with a `transform` function, renames the nodes the run is waiting
   at with `node_map`, validates the result against the new state model, and records a
   `run.migrated` event. A state that does not fit the new model refuses the migration.

## Not covered

State that is shared between runs belongs to memory, which will get an RFC of its own
when that package lands. Subgraph state is mapped with the `input` and `output`
functions of the node that holds the subgraph and follows the same rules.
