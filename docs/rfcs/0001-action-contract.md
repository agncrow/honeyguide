# RFC 0001: The action contract

| | |
|---|---|
| Status | Accepted |
| Schema version | `honeyguide.action/v1` |
| Code | `honeyguide.core.actions`, `honeyguide.actions.ledger`, `honeyguide.actions.plane` |
| Guide | [Governed write-back](../guides/write-back.md) |

## Summary

An agent never writes to an external system. It hands a typed *proposal* to the action
plane and gets a *result* back. This RFC fixes the records that cross that boundary, how
an action is identified, the states an action moves through, and what a caller may rely
on.

## Why this needs a contract

Four parties read these records and none of them is the code that wrote them: the model
that is offered an action as a tool, a policy engine that may run outside Python, the
person who approves a change, and whoever reads the audit trail later. Code built on
another framework can also propose through `ActionPlane.propose`. All of them need the
records to mean the same thing next year.

## The proposal

```json
--8<-- "docs/rfcs/examples/action-proposal.json"
```

| Field | Meaning |
|---|---|
| `schema_version` | Always `honeyguide.action/v1`. |
| `action` | The name of a registered action. |
| `params` | The action's parameters. They are validated against the action's parameter model. |
| `rationale` | Why the proposer wants the change, in a sentence. |
| `evidence` | References to the context behind the proposal. Each has `kind`, `ref` and `note`. |
| `provenance` | The labels of the data that influenced the proposal. Each label has a `source`, a `trust` level, `constrained` and `flags`. |
| `proposed_by` | The node that proposed it, or `user:<id>` for a proposal from outside a run. |

The `trust` level of a label is 0 for `external` (written outside the tenant), 1 for
`user`, 2 for `tenant_verified` and 3 for `system`. `constrained` is true for data that
passed through a constrained extraction, such as an enum or a validated id, and so
cannot carry instructions in free text. `flags` are markers a detector has set, such as
`injection_suspected`.

Rules:

1. `provenance` and `proposed_by` are set by the runtime from what it observed. A model
   cannot set them. The tool a model is offered has the action's parameters and
   `rationale`, and nothing else.
2. `rationale` is shown to approvers and recorded. It is never an input to validation or
   to policy.
3. `evidence` holds references, never copies of the context.
4. The proposal says what is wanted. It never says what will be written. The action's
   declaration turns the parameters into a write, and the plane works out the change.

## Identity

Every action has an `action_id`. It identifies one intent.

| Where the proposal comes from | The id is derived from |
|---|---|
| A node or an agent in a run | the run id, the node visit, and the position of the call in that visit |
| `ActionPlane.propose` | the tenant and the caller's `idempotency_key` |

Rules:

1. Submitting the same id again continues the same action. It never starts a second
   one. A node that is executed again after a crash therefore proposes the same action.
2. An id can be used for one proposal only. The same id with another `action` or other
   `params` is refused. `rationale`, `evidence` and `provenance` are not part of that
   comparison.
3. An id belongs to one tenant. Another tenant that presents it is refused.
4. The `action_id` is the idempotency key the plane sends to the target, where the
   target supports one.

## The diff

The plane reads the record and works out the exact change. The proposer never supplies
it.

| Field | Meaning |
|---|---|
| `connector`, `object_type`, `record_id` | The record. `record_id` may be empty for a create, and is empty for a call. |
| `operation` | `update`, `create`, `call`, `delete` or `several`. A call runs an operation that leaves no record to read, such as a tool on an MCP server: `object_type` names the operation and `changes` hold its arguments. `several` is an action that writes several records of one system. |
| `record_version` | The version the record had when it was read. Empty for a create or a call, and for a delete whose record is already gone. |
| `changes` | One entry per field whose value would change: `field`, `before`, `after`. A delete lists every field of the record, each with `after` empty. |
| `parts` | For `several`: the diff of each write, in the order the writes are made. Empty otherwise. |

Rules:

1. A field that already holds the intended value is not in `changes`. An update with no
   changes ends as `noop`.
2. The hash of a diff is the SHA-256 of its canonical JSON: keys sorted, no whitespace.
   `record_version` is part of it.
3. An approval is given for one diff hash. If the record changes, the diff and its hash
   change, and the approval does not apply to the new diff.
4. A call is never read back. When its outcome is unknown, it ends as `needs_human`,
   unless the target runs a call with the same idempotency key at most once.
5. A delete of a record that is gone ends as `noop`. A delete whose outcome is unknown
   is made when the record is gone, and not made when it is still there.
6. `parts` is left out of the hash of a diff that has none, so a diff for one record
   has the same hash as before diffs had parts. The writes of `several` are approved
   together: one approval is given for the hash of the whole diff. Each of them is for
   another record.

## The result

```json
--8<-- "docs/rfcs/examples/action-result.json"
```

`status` is one of:

| Status | Final | Was anything written? |
|---|---|---|
| `succeeded` | yes | Yes. |
| `noop` | yes | No. The record already had the values. |
| `shadowed` | yes | No. Shadow mode recorded what would have happened. |
| `invalid` | yes | No. |
| `denied` | yes | No. |
| `rejected` | yes | No. |
| `expired` | yes | No. |
| `blocked` | yes | No. |
| `conflict` | yes | No. |
| `failed` | yes | No. |
| `cancelled` | yes | No. |
| `needs_human` | yes | Unknown. A person has to look. |
| `awaiting_approval` | no | Not yet. |
| `pending_retry` | no | Not yet, or not known yet. `retry_after` says when to submit again. |

Rules:

1. `ok` is true for `succeeded`, `noop` and `shadowed`, and for nothing else.
2. A final status does not change, with one exception: an action that was `cancelled`
   because its run ended is reopened if that run is retried, unless it has been compensated.
3. A caller that meets a status it does not know treats it as not `ok`.
4. `reasons` are written for people and for models. Code does not parse them.
5. For a call, `receipt.output` holds what the target answered. It comes from outside the
   tenant, so the runtime labels the node visit with it, as it labels a tool's result.
6. For an action that writes several records, `receipt.parts` holds the receipt of each
   write that was made, in order. Such an action can end after some of its writes were
   made, as `failed`, `conflict`, `blocked`, `denied`, `rejected`, `expired`, `cancelled` or
   `needs_human`: those stay in place, and the last entry of `reasons` names them. Updates
   among them can be compensated.

## The approval request

When policy asks for a person, the plane raises a request for one exact diff. This is
the record an inbox shows.

??? example "An approval request"

    ```json
    --8<-- "docs/rfcs/examples/approval-request.json"
    ```

| Field | Meaning |
|---|---|
| `status` | `pending`, `approved`, `rejected`, `expired` or `void`. |
| `summary`, `diff`, `diff_hash`, `record_version` | The change the approver is asked about. |
| `rationale`, `risk` | The proposer's reason, and the action's risk class from 1 (low) to 4 (critical). |
| `reasons` | Why policy asked for approval. When some of the writes of an action are made already, the last entry names them: the request is about the rest. |
| `provenance` | A summary of the data behind the proposal: the least trusted level, whether free text from outside the tenant was involved, flags and sources. |
| `approvers`, `required` | The identities that may decide, and how many different people have to approve. |
| `decisions` | The votes so far: who, under which identity, for whom if they are a delegate, and a comment. |
| `timeout_seconds`, `expires_at`, `on_timeout`, `escalate_to`, `escalated` | When the request ends without a decision, and what happens then. |

Rules:

1. A request is bound to its `diff_hash`. It is never changed to describe another diff.
   When the diff changes, the request becomes `void` and a new request is raised.
2. One rejection rejects the request. It is approved when `required` different people
   have approved. Nobody votes twice on one request.
3. The person who requested a change cannot approve it, unless the deployment allows
   self-approval.
4. A request that is `approved`, `rejected`, `expired` or `void` does not change again.

## States in the ledger

The ledger holds one row per action. A row changes state only by a compare-and-set on
the state it is in, so two workers that hold the same action cannot both move it.

| State | Meaning | Status the caller sees |
|---|---|---|
| `proposed` | Recorded. Not validated, previewed or decided yet. | `pending_retry` |
| `awaiting_approval` | Policy asked for a person. | `awaiting_approval` |
| `ready` | Allowed by policy or by an approver. | `pending_retry` |
| `reserved` | Holds its idempotency key and its place under the caps. | `pending_retry` |
| `executing` | A worker claimed the write and may be sending it. | `pending_retry` |
| `written` | The target acknowledged the write. Not read back yet. | `pending_retry` |
| `uncertain` | The write may or may not have been applied. | `pending_retry` |

The other twelve states are final and carry the name of their status: `invalid`,
`denied`, `blocked`, `rejected`, `expired`, `shadowed`, `noop`, `succeeded`, `conflict`,
`failed`, `needs_human` and `cancelled`.

??? example "A ledger row"

    ```json
    --8<-- "docs/rfcs/examples/action-record.json"
    ```

Every change of state appends a stage event to the action's history, in the same
transaction. For an action that belongs to a run, the stages are also written to the
run's journal as `action.stage` events. A stage is named after the state it leads to,
except for these, which say more about what happened:

| Stage | When |
|---|---|
| `validated`, `previewed`, `decided` | Recorded together with the move out of `proposed`. |
| `approval_requested`, `approved` | A person was asked, and said yes. |
| `approval_void`, `approval_missing`, `diff_changed` | The record changed, so the action is previewed and decided again. |
| `rebased` | The record changed in other fields only, and the decision still stands. |
| `version_conflict`, `rate_limited`, `transient_error` | The target refused an attempt in a way that can be retried. |
| `claim_expired` | The worker that claimed the write is gone. |
| `part_written` | One write of an action that writes several records was made, and the next one is about to be sent. |
| `reconciled` | The plane found out whether a write was applied. |
| `verified`, `verification_failed` | The record was read back. |
| `reopened` | A cancelled action was taken up again by its retried run. |
| `resolved`, `compensated` | An operator recorded an outcome, or undid the write. |

## What a caller may rely on

1. The plane is the only component that calls a connector's write methods.
2. No write is sent before validation, preview, a policy decision and, where policy
   asks for it, an approval of that exact diff.
3. A policy engine that fails or cannot be reached denies. It never allows.
4. While one worker's claim on a write is live, no other worker sends that write. After
   the claim expires, the plane finds out what happened before it sends anything again.
5. On a target with idempotency keys, an action changes the record at most once, also
   when workers crash or answers are lost.
6. On a target with conditional writes and no idempotency keys, the plane decides from
   the record's field values whether a write arrived. It sends a write again only when
   the fields still hold the values from before the write, and only after it has read
   the record again. If the record has changed since the decision, the change is
   previewed and decided again first. If someone else changed the fields the action
   writes, the action ends as `needs_human`. The plane does not guess.
7. Two limits are stated, not hidden. Without idempotency keys, a write that arrived and
   was then set back to exactly the old values by someone else looks like a write that
   never arrived, and is made again. On a target with neither idempotency keys nor
   conditional writes, a writer that stalls for longer than its claim and then continues
   can send the same values a second time.
8. An action that writes several records makes its writes in order, one at a time, each
   with its own idempotency key (the action id, a colon and the write's number). Each
   write is recorded before the next is sent, so at most one is in flight, and after a
   crash the plane finds out about that one write and goes on from there. The records of
   the writes not made yet are read again first, and if one of them changed, the rest is
   decided again. The writes are not atomic: a write that is refused leaves the earlier
   ones in place.
9. An action ends in a state that says that nothing was written only when that is known.
   When the answer to a write was lost, and the write was going to be sent again with the
   same key, but the action ends before the target has answered, for example because its
   attempts ran out or a kill switch was set, then it ends as `needs_human`.

## Not covered

Deleting records, changing several records in one action, and the connector interface
are outside this RFC. The connector interface is described in the
[write-back guide](../guides/write-back.md#connectors).
