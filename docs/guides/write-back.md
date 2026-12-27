# Safe actions

An agent that reads is easy to live with. An agent that changes a CRM, a billing system
or a ticket queue is a different matter: a wrong write is visible to customers, a
repeated write corrupts data, and "the model decided" is not an answer anyone accepts
after an incident.

In Honeyguide, writes go through the action plane. An agent *proposes* a typed action,
and the **action plane** decides and writes. The plane is ordinary deterministic code. It is the only
component that calls a connector's write methods, and it is where validation, policy,
approval, idempotency and the audit trail live.

Writing results back into a system of record is often called *write-back*. Honeyguide
calls this area *safe actions*: an *action* is the typed change an agent proposes, and a
*governed write* is a write that went through the action plane. A write that a tool or
a step makes on its own goes around all of this. The runtime cannot see what a tool's
code does, so keeping writes out of tools and steps is a rule your code keeps; the
[security model](../architecture/security.md#writes-to-other-systems) lists what the
runtime does enforce for tools.

The examples on this page are files in `examples/write-back`. Their output is recorded
and checked by the test suite. They use the simulated CRM that ships with Honeyguide, so
they need no server and no API key.

## The path of a write

Every proposal goes through the same stages. Each one is recorded in the plane's ledger.

| Stage | What happens |
|---|---|
| validate | The parameters match the action's schema. The fields are on the action's allowlist and writable in the target. The action's business rules hold. |
| preview | The plane reads the record and works out the exact change, field by field. |
| decide | Policy sees the change, the risk class, how much was changed recently, and where the data behind the proposal came from. It answers allow, deny or ask a person. |
| approve | When policy asks for it, a person approves that exact change. |
| guard | Kill switches, blast-radius caps, the rate limit and the circuit breaker are checked. |
| reserve | The action takes its idempotency key and its place under the caps. |
| execute | The plane sends the write. On a target with conditional writes, the target refuses it if the record has changed since the preview; on one without, the plane reads the record again right before the write. |
| verify | The plane reads the record back and compares it with what it wrote. |
| reconcile | When the outcome of a write is unknown, the plane finds out before it tries again. |

An action moves from stage to stage by a compare-and-set on its ledger row. A step that
runs twice after a crash proposes the same action, finds the row, and continues from
where the action stands. That keeps a repeated step from causing a second write. What a
worker that stalls in the middle of a write can do depends on the target:
[Writes to other systems](../architecture/guarantees.md#writes-to-other-systems) has the
cases.

## A first governed write

### Declare the actions

An action is declared once. The declaration fixes the object, the fields the action may
touch, its risk class and its business rules. A model can ask for the action by name
with parameters. It cannot widen what the action does.

```python
--8<-- "examples/write-back/first_action.py:actions"
```

The function receives the validated parameters and returns the write it wants:
`Write.update(record_id, changes)`, `Write.create(fields, record_id=None)`,
[`Write.delete(record_id)`](#deletes), or `Write.call(arguments)` for an operation that
leaves no record to read back, such as a tool on an [MCP server](mcp.md).
[`Write.several(...)`](#several-writes-in-one-action) makes several of them one action.
Its docstring is the description a model sees. The parameter model must be defined at
module level.

An *invariant* is a business rule. It returns a message when the proposed write breaks
the rule and `None` when it holds. It may be async, and it gets a `Check` with:

| Attribute | What it is |
|---|---|
| `check.params` | The validated parameters. |
| `check.record` | The record as it is now, or `None` for a create and for an action that writes several records. |
| `check.records` | For an action that writes several records: each record as it is now, in the order of the writes (`None` for a create). |
| `check.write` | The write the action asked for. |
| `await check.read(object_type, record_id)` | Another record from the same system, or `None`. |
| `await check.query(object_type, where)` | Records whose fields equal the given values. |
| `check.scope`, `check.proposal` | Who is acting, and the proposal with its rationale. |

Options of `actions.action(...)`:

| Option | Default | Meaning |
|---|---|---|
| `connector`, `object_type` | required | The system and the object this action writes to. |
| `fields` | every writable field | The fields this action may write. Anything else is refused. |
| `risk` | `"low"` | `"low"`, `"medium"`, `"high"` or `"critical"`. Policy decides what each means. |
| `description` | the docstring | What a model is told about the action. |
| `reversible` | `True` | `False` refuses [compensation](#undo-a-write). |
| `approvers` | none | Who may approve when policy asks for approval and names nobody. |
| `approval_timeout` | 24 hours | Seconds a request waits for a decision. |
| `on_timeout`, `escalate_to` | `"expire"` | `"escalate"` hands an unanswered request to `escalate_to` once before it expires. |
| `batch_key` | none | Groups requests so that a person can decide them together. |
| `max_attempts` | 4 | How often the write is sent before the action fails. |

### Wire it up

```python
--8<-- "examples/write-back/first_action.py:setup"
```

The runtime and the plane get the same connectors. The runtime reads through them
(`ctx.lookup`), the plane writes through them. `plane.connect(runtime)` lets the plane
wake a run when the approval it waits for is decided.

### Propose from a node

```python
--8<-- "examples/write-back/first_action.py:node"
```

`ctx.propose` returns an `ActionResult`. A refusal is a result, not an exception, so the
node can route on it.

```bash
uv run python examples/write-back/first_action.py
```

```text
--8<-- "examples/write-back/expected/first_action.txt"
```

### Propose from an agent

Give an agent the names of the actions it may propose:

```python
--8<-- "examples/write-back/untrusted_text.py:workflow"
```

Each action becomes a tool for the model, named `propose_` plus the action's name with
dots written as two underscores (`propose_lead__assign_owner`). Its parameters are the
action's parameter schema plus a `rationale`, one sentence that is shown to approvers.
The model receives the result as the tool's answer, including the reasons for a refusal,
and can correct itself.

### Propose from other code

The plane does not need a workflow. A script, a web handler or an agent built on another
framework calls `plane.propose`:

```python
--8<-- "examples/write-back/outside_a_workflow.py:propose"
```

The idempotency key names the intent. A second call with the same key is the same action
and never a second write. Inside a run you do not pass a key: the runtime derives the
action's identity from the run, the node visit and the position of the call.

### What comes back

`ActionResult` has `status`, `reasons`, the `diff`, the `receipt` of the write, the
`action_id`, and `ok` (true for `succeeded`, `noop` and `shadowed`).

| Status | Meaning | Was anything written? |
|---|---|---|
| `succeeded` | The target accepted the write, and the record read back holds it. | Yes |
| `noop` | The record already had these values. | No |
| `invalid` | The parameters, the field allowlist or an invariant refused it, the record does not exist, or no such action is registered. | No |
| `denied` | Policy refused it. | No |
| `rejected` | An approver said no. | No |
| `expired` | Nobody decided on the approval request in time. | No |
| `blocked` | A kill switch or a blast-radius cap stopped it, or it waited too long on a throttle or an open circuit breaker. | No |
| `shadowed` | Shadow mode: the change was recorded and not made. | No |
| `conflict` | The record kept changing underneath the action. | No |
| `failed` | The target rejected the write, the attempts ran out, or the record disappeared. | No |
| `needs_human` | The outcome of a write is unknown and could not be found out, or the target accepted a write that the record does not hold. A person has to look, and `reasons` says what the target or the connector answered last. | Unknown |

Two more statuses are waiting states: `awaiting_approval` and `pending_retry`. A node
never sees them. The runtime pauses the run until the decision arrives or the retry is
due, and `ctx.propose` returns when the action has reached one of the statuses above.
Code that calls `plane.propose` directly does see them, with `retry_after` set.

`cancelled` appears only when you list actions. It marks an action whose run ended while
the action was still waiting. See [Runs that end early](#runs-that-end-early).

An action that [writes several records](#several-writes-in-one-action) can end after some of
its writes were made. Whatever its status is then, the last of its `reasons` says which they
are.

If the read-back itself fails, the action still ends as `succeeded`, because the target
accepted the write, and the result's `reasons` say that it could not be read back. A
record that someone changed again right after the write is `succeeded` as well, with the
fields named in the reasons.

## Policy

Policy is deterministic: rules in Python or in a policy language, never a model. It
answers one of three things: allow, deny, or require approval.

Without a `policy` argument the plane uses `default_policy()`:

- critical actions are denied;
- high-risk actions need approval;
- deletes need approval;
- anything influenced by data that a detector flagged as a suspected prompt injection
  needs approval;
- medium-risk actions need approval when free text from outside the tenant influenced
  them;
- everything else is allowed.

### Rules in Python

Start from the default policy or from an empty `RulePolicy`, and add rules:

```python
--8<-- "examples/write-back/outside_a_workflow.py:policy"
```

```python
--8<-- "examples/write-back/outside_a_workflow.py:plane"
```

Every rule whose condition holds counts. A deny wins over a required approval, which
wins over an allow. If no rule matches, the policy's `default` applies;
`RulePolicy(default="deny")` makes an allowlist. A rule that raises an exception denies
the action. `require_approval` also takes `required_approvals` for a quorum.

A rule's condition receives a `PolicyInput`:

| Field | What it holds |
|---|---|
| `tenant_id`, `principal` | Who is acting, from the authenticated scope. |
| `action`, `risk`, `params` | The action, its risk class and its parameters. |
| `connector`, `object_type`, `record_id`, `operation` | The target. |
| `diff`, `changed_fields()` | The exact change. |
| `record` | The current field values of the record. |
| `provenance` | Where the data behind the proposal came from. See [below](#where-the-data-came-from). |
| `blast_radius` | Records changed already: `tenant_last_hour`, `workflow_last_hour`, `run`. |
| `origin` | The run, workflow, node and mode the proposal came from. |
| `compensates` | The action this one undoes, when it is a compensation. |

### Open Policy Agent and Cedar

`OpaPolicy` asks an Open Policy Agent server. The input document is posted to
`{base_url}/v1/data/{path}`, and the rule answers with an object:

```python
from honeyguide.actions import OpaPolicy

policy = OpaPolicy("http://localhost:8181", path="honeyguide/actions/decision")
```

```rego
package honeyguide.actions

default decision := {"effect": "deny", "reasons": ["no rule matched"]}

decision := {"effect": "allow"} if input.risk_level <= 1

decision := {
    "effect": "require_approval",
    "reasons": ["untrusted text influenced a medium-risk change"],
    "approvers": ["role:sales-ops"],
} if {
    input.risk_level == 2
    input.provenance.has_untrusted_text
}
```

`CedarPolicy` evaluates Cedar policies in process. It needs the `cedar` extra
(`honeyguide-actions[cedar]`). Cedar answers allow or deny, so approval is expressed
with `context.approved`: a request that is denied as it is and allowed with `approved`
set needs approval.

```python
from honeyguide.actions import CedarPolicy

policy = CedarPolicy(
    """
    permit(principal, action, resource) when { context.risk <= 1 };
    permit(principal, action, resource) when { context.risk == 2 && !context.has_untrusted_text };
    permit(principal, action, resource) when { context.risk <= 3 && context.approved };
    """,
    approvers=["role:sales-ops"],
)
```

Both engines fail closed. If the OPA server cannot be reached or returns no decision,
and if a Cedar policy cannot be evaluated, the answer is deny. An outage of the policy
engine never becomes permission to write. `OpaPolicy(..., fail_closed=False)` asks a
person instead of denying. The same holds for an engine of your own: if its `decide`
raises, the plane denies.

`CompositePolicy([first, second])` asks several engines. The most restrictive answer
wins.

## Where the data came from

The runtime labels every piece of data with its source and a trust level: the run's
input, each field read through `ctx.lookup`, each tool result. The labels travel with
the data through the state and through handoffs, and they arrive at the plane with the
proposal. The agent's code does nothing for this, and a model cannot remove a label.

That is what lets policy tell a change computed from the tenant's own structured data
from a change that untrusted external text had a hand in.

A node reads records with `ctx.lookup(connector, object_type, record_id, fields=None)`
and `ctx.query(connector, object_type, where)`. Both are journaled like every other
call, and both label what they return, field by field.

```bash
uv run python examples/write-back/untrusted_text.py
```

```text
--8<-- "examples/write-back/expected/untrusted_text.txt"
```

The trust level of a field comes from the connector's schema. In the simulated CRM a
lead's `Description`, `Company` and `Email` are `external`, because a visitor typed
them into a form, and `Region` or `OwnerId` are `tenant_verified`.

Code that calls `plane.propose` directly has no runtime to track its data. It says where
the data came from itself:

```python
--8<-- "examples/write-back/outside_a_workflow.py:provenance"
```

### When text should inform a change { #constrained-values }

Asking a person is the safe default, and it fills a queue when every lead arrives with a
description. Often the text only has to *inform* the change: the description decides
whether the lead is an enterprise lead, and plain rules decide who gets enterprise
leads. Then keep the text away from the code that decides what is written, and let only
values through that cannot hold a sentence. There are two ways to do it.

**A quarantine block in one node.** Reads and model calls made on the context that
`ctx.quarantine()` yields stay in the block. The only way out is `release`. It takes a
number, a boolean, an enum member, a date, a time, a duration, a UUID, `None`, a string
from the list `allowed`, and a string of at most 128 characters that matches `pattern`
completely. Lists, mappings and pydantic models are taken when everything in them
passes. The keys of a mapping are checked like values, because the keys of a model's
answer are chosen by the model. A string in a pydantic model is checked as well, also
when its field is a `Literal`: pass the values in `allowed`, or use an enum. Anything
else raises `ValidationFailedError`.

```python
--8<-- "examples/write-back/constrained_values.py:quarantine"
```

**A constrained handoff between two nodes.** The node that reads the text passes a
message whose type has no room for text to the node that writes. See
[constrained handoffs](agents.md#constrained-handoffs) for the type and its rules.

```bash
uv run python examples/write-back/constrained_values.py
```

```text
--8<-- "examples/write-back/expected/constrained_values.txt"
```

In both cases the description is still a source of the change, and the ledger says so.
Its label is marked as constrained, and the default policy does not count a constrained
label as free text from outside.

Four things to know before you rely on this:

- **A quarantine block keeps labels apart, not variables.** Python does not stop code
  after the block from using `lead`. A value that is taken out without `release` has
  lost its label, so take nothing else out.
- **The labels are kept per node visit, not per value.** A node starts with the labels
  of everything in the state and of the handoff it received, and each read adds to
  them. Whatever the node then writes into the state carries all of them. So read the
  text inside the quarantine block, or in the node that sends the constrained handoff,
  and do not put the text into the state: a later node would start with its label. For
  the same reason the node that sends a constrained handoff must not update the state in
  that visit.
- **A constrained value can still be wrong.** A model that was talked into something can
  release `enterprise` for a lead that is not one. What the text can no longer do is
  name the owner, add a field or change the instruction. Bound what the values can cause
  with the action's own checks: its parameters, its
  [invariants](#declare-the-actions) and policy.
- **The check looks at the shape of a value, not at how strict the pattern is.** A
  pattern such as `.*` lets a sentence of 128 characters out. Write patterns for
  identifiers and codes.

## Approval

A person approves one exact change. The request holds the diff, and the approval is
bound to it.

```python
--8<-- "examples/write-back/approve_a_change.py:action"
```

```python
--8<-- "examples/write-back/approve_a_change.py:decide"
```

While the person decides, the run is paused in the database and holds no worker. The
decision wakes it. The approver does not write: the run writes when it continues.

If the record changes after the request was made, the change the person saw no longer
exists. The approval does not apply to a different change, so the person is asked again:

```bash
uv run python examples/write-back/approve_a_change.py
```

```text
--8<-- "examples/write-back/expected/approve_a_change.txt"
```

### Who may approve

Approvers are identities: `user:dana`, `role:sales-ops`, `group:emea-leads`. They come
from the policy rule that asked for approval, else from the action's `approvers`, else
from the plane's `default_approvers` (`role:approver`). A person matches through their
user id, their roles and their groups. The requester of a change cannot approve it
unless `allow_self_approval` is set.

### The approval API

`plane.approvals` is the approval store. An application builds its inbox on it.

| Call | What it does |
|---|---|
| `inbox(scope)` | Pending requests this person may decide, oldest first. |
| `approve(approval_id, scope=..., comment="")` | Record a yes. With a quorum, the request stays pending until enough people agree. |
| `reject(approval_id, scope=..., comment="")` | Record a no. One rejection rejects the request. |
| `decide_batch(batch_key, scope=..., approve=...)` | Decide every pending request of a batch that this person may decide. |
| `delegate(tenant_id=..., from_identity=..., to_identity=..., expires_at=None)` | Let someone else decide on behalf of a user or a role. |
| `revoke_delegation(...)`, `delegations(tenant_id)` | Withdraw and list delegations. |
| `list_requests(tenant_id=..., status="pending")`, `get(approval_id)` | Look requests up. |

A request (`ApprovalRequest`) shows the approver what they need: `summary` and `diff`,
the agent's `rationale`, the `risk`, the `reasons` policy gave for asking, and the
`provenance` of the data behind the proposal.

### Timeouts

A request waits for `approval_timeout` seconds, 24 hours by default. Then it expires,
and the action ends as `expired`. With `on_timeout="escalate"` it goes to `escalate_to`
once, for the same time again, before it expires.

### How strictly an approval is bound

`PlaneSettings(approval_binding=...)` has two values:

- `"version"`, the default: any change to the record voids the approval.
- `"fields"`: the approval survives a change to *other* fields of the record, as long as
  the approved field changes are identical. Policy is asked again before the write, and
  when it now wants other approvers, or more of them, a new request goes out.

## Guards

Guards stop writes that policy would allow one at a time.

```bash
uv run python examples/write-back/outside_a_workflow.py
```

```text
--8<-- "examples/write-back/expected/outside_a_workflow.txt"
```

**Kill switches.** A kill switch stops writes for everything, for one tenant, one
connector, one workflow or one action:

```python
--8<-- "examples/write-back/outside_a_workflow.py:kill-switch"
```

The scopes are `global`, `tenant:<id>`, `connector:<name>`, `workflow:<name>` and
`action:<name>`. `plane.controls.release(scope)` lifts one. Switches are checked before
an action reserves its place and again just before the write is sent. They live in the
database, so every process sees them.

**Blast radius.** `BlastRadius(tenant_per_hour=..., workflow_per_hour=..., per_run=...)`
caps how many records may be changed. A write beyond a cap is `blocked`.
`PlaneSettings(tenant_blast_radius={...})` sets caps for single tenants.

**Rate limit and circuit breaker.** `writes_per_second` limits the writes a process
sends to one connector. After a rate-limit answer from the target, all writes of that
tenant to that connector wait for the time the target asked for. A circuit breaker per
connector opens after repeated failures and lets a trial call through after a cooldown.
An action that waits on these for longer than `pending_deadline_seconds` ends as
`blocked`.

## When the target system fails { #when-the-target-misbehaves }

| The target answers | The plane |
|---|---|
| The record changed (version conflict) | Reads the record again and starts over from the new state. If the record changes more than `max_conflicts` times, the action ends as `conflict`. |
| Slow down (rate limit) | Waits for the time the target asked for. This does not count as an attempt. |
| A transient error | Tries again with backoff, up to `max_attempts`, then `failed`. |
| A rejection | Ends as `failed` with the target's message. |
| Nothing: a timeout, a lost connection, a crash | Does not know whether the write happened. It reconciles. |

```bash
uv run python examples/write-back/when_the_target_misbehaves.py
```

```text
--8<-- "examples/write-back/expected/when_the_target_misbehaves.txt"
```

### Reconciliation

After an unknown outcome the plane finds out what happened before it sends anything
again. How well it can do that depends on what the target offers:

| The target offers | How the plane finds out |
|---|---|
| Idempotency keys and a lookup by key | It asks whether a write with the action's key exists. The answer is exact. |
| Idempotency keys, no lookup | It compares the record's fields with what it wrote. If that is unclear, it sends the write again with the same key, which the target applies at most once. |
| Conditional writes only | It compares the fields. If they hold the new values, the write happened. If they hold the old values, it did not, and the write is sent again. If someone else changed the same fields in the meantime, nobody can tell, and the action ends as `needs_human`. |

A connector declares what its target offers in its `capabilities`. A create is checked
in the same way: by its key, or by reading the record when the action chose the id. A
create with no id on a target without idempotency keys cannot be checked and ends as
`needs_human`.

When the answers to a write sent again go on getting lost, the attempts are as far apart
as after any other transient error. An action whose answers were all lost does not end as
`failed`, `blocked` or `expired`, which would say that nothing was written: it ends as
`needs_human`.

### When a person has to look

`needs_human` means: the plane will not guess, and it will not write again. It is also
where an action ends when the target reported success and the record read back does not
hold the values. An operator checks the target and records what they found:

```python
--8<-- "examples/write-back/when_the_target_misbehaves.py:resolve"
```

The resolution is stored with the action and in its history.

### Undo a write

`compensate` undoes a succeeded update by writing the previous values back:

```python
--8<-- "examples/write-back/when_the_target_misbehaves.py:compensate"
```

The compensation is a new action. It goes through policy, approval, the guards and the
ledger like any other write. It reverts only the fields that still hold the value the
original action wrote. A field that someone has changed since is left alone and named in
the compensation's rationale. Created records are not deleted, a delete cannot be undone,
and an action declared with `reversible=False` cannot be compensated. An action that
[writes several records](#several-writes-in-one-action) can be compensated when all the
writes it made are updates, also when it stopped before making all of them.

## Crashes

The dangerous moment of a write is the gap between sending the request and recording the
answer. `examples/write-back/crash_during_a_write.py` kills a worker process on both
sides of that gap and lets a second worker finish the run:

```bash
uv run python examples/write-back/crash_during_a_write.py
```

```text
--8<-- "examples/write-back/expected/crash_during_a_write.txt"
```

Before a worker sends a write it *claims* it in the ledger for `claim_seconds`. A second
worker that finds a claimed write waits for the claim to expire, then reconciles as
described above. A claim lasts longer than `write_timeout`, so a worker that works
normally has given up its write by then. With `write_timeout=None` a write may take as
long as it takes, and its worker renews the claim meanwhile. A worker that stalled past its
claim, in a long pause for example, can still send its write late. Whether the target then
refuses it depends on what the target offers:
[Writes to other systems](../architecture/guarantees.md#writes-to-other-systems) has the
cases.

## Deletes

`Write.delete(record_id)` deletes a record:

```python
--8<-- "examples/write-back/merge_duplicates.py:delete"
```

A delete goes through the same stages as any other write. What is different:

- **The preview lists what will be gone.** The plane reads the record, and the diff names
  each field with the value it holds. That is what an approver sees, on the approvals
  page and in Slack.
- **A person approves it.** `default_policy()` asks for approval of every delete, with
  the rule `delete`, because a delete cannot be undone. A rule of your own can test
  `"delete" in request.operations()`.
- **The approval is bound to the record as it was.** If the record changes after the
  preview, the delete is previewed and decided again. Salesforce takes no condition on a
  delete, so its connector reads the record's last modified date right before it
  deletes, and an edit made between that read and the delete is not seen.
- **A record that is already gone ends as `noop`.** After a lost answer the plane reads
  the record: gone means deleted.
- **It cannot be compensated.**

The connector must be a `DeleteConnector`: a [connector](#connectors) with a `delete`
method. `SimulatedCrm` and the [Salesforce connector](#salesforce) are. The example in
the next section shows a delete waiting for approval, what the approver sees, and the
same delete proposed again later.

## Several writes in one action

Some changes are several writes that belong together. Merging two duplicate leads is one:
rate the lead that stays, move the other lead's task to it, and delete the other lead.
`Write.several(...)` makes such writes one action:

```python
--8<-- "examples/write-back/merge_duplicates.py:merge"
```

- **One decision, one approval.** Policy decides on all the writes together, and one
  approval covers them all; the approver sees them as a numbered list.
  `request.operations()` gives a policy rule the operations of all the writes, and
  `request.writes()` their number.
- **Other object types of the same system.** A write names another object type with
  `object_type=`, and its fields go on the action's allowlist as `"Type.Field"`, like
  `"Task.WhoId"` above.
- **Rules over all the records.** An invariant gets each record as it is now in
  `check.records`, in the order of the writes.
- **One write per record.** An action that writes one record twice is refused as
  `invalid`: the diffs are made before anything is written, so the second write would be
  for a record that the first one has changed by then. Put the changes to a record into one
  write.
- **In order, each one recorded.** The writes are made in the order given, each with its
  own idempotency key: the action's id, a colon and the write's number. Each write is
  recorded in the ledger, as the stage `part_written`, before the next one is sent. After
  a crash the plane finds out about the one write that may have been in flight, as in
  [reconciliation](#reconciliation), and goes on from there. A write whose record already
  holds its values is skipped.
- **A record that changes halfway.** When someone changes a record before its turn comes,
  the writes that are made stay as they are, and the rest is previewed and decided again. An
  approver is told that this is about the rest, and which writes are made. Invariants are
  not asked a second time, because they are for the records as they were before the first
  write.
- **Not atomic.** Most systems cannot change several records in one transaction, so a
  write that is refused leaves the earlier ones in place. The action ends as `failed`, and
  its reasons say which writes were made. The same goes for an action that ends halfway for
  another reason: an approver rejects the rest, a cap or a kill switch stops it, its run
  ends. When the writes made were updates, `compensate` writes the previous values back, the
  last write first. Created and deleted records stay as they are, so put a delete last.
- **Counted per record.** One action writes at most `MAX_WRITES` records, 50, and a
  `Write.several` cannot hold another one. The blast-radius caps count each record, and of an
  action that ended halfway the records it wrote. The result's `receipt.parts` holds the
  receipt of each write made.

`examples/write-back/merge_duplicates.py` deletes a lead, merges two duplicates, has a
merge refused by the invariant, and has a merge stopped at its last write, which is then
compensated:

```bash
uv run python examples/write-back/merge_duplicates.py
```

```text
--8<-- "examples/write-back/expected/merge_duplicates.txt"
```

## Runs that end early

A run can end while one of its actions still waits: an operator cancels it, or another
branch fails. The plane's housekeeping notices once the action has sat untouched for
`orphan_seconds`, five minutes by default, and closes what the run left behind:

- A write that was in flight is reconciled, so the ledger says whether it happened.
- An action that was waiting, for an approval or for a retry, is set aside as
  `cancelled`. Its pending approval request is withdrawn, so nobody is asked to decide
  on a change that will not happen, and it gives back its place under the caps. If it had
  made some of [several writes](#several-writes-in-one-action), its reasons say which, and
  those keep their place.

Nothing is written for a run that has ended, even if a person approves afterwards. If
the run is retried with `runtime.retry`, the action is reopened and starts over from the
record as it is then. An approval that was given for exactly the same change still
stands, and writes that were made are not made again. An action that has been compensated
in the meantime stays closed.

## Shadow mode and evaluation runs

In shadow mode the plane does everything up to the decision and writes nothing. The
action ends as `shadowed`, with the diff it would have written and what policy would
have said: `would be written`, `would need approval` or `would be denied`. This is how a
new workflow is tried against production data.

| Switch | Scope |
|---|---|
| `runtime.start(..., mode="shadow")` or `plane.propose(..., mode="shadow")` | One run, or one call. |
| `PlaneSettings(shadow_tenants={"acme"})` | Every action of those tenants. |
| `PlaneSettings(shadow=True)` | Every action. |

An action that was asked for before shadow mode was turned on, and approved after, is not
written either: the plane looks at the switch again right before it writes.

Runs in `eval` or `replay` mode write only to connectors that are marked as simulated,
like the simulated CRM. Against any other connector their actions are shadowed, unless
`writes_in_eval` is set.

## Housekeeping

Some work belongs to no run: expiring approval requests, waking a run whose wake-up was
lost, continuing actions that were proposed outside a workflow, also when the record could
not be read at first, reconciling writes that a dead run left in flight, and cancelling
actions of runs that have ended. `plane.tick()` does one round of it and returns what it
did. `plane.sweep_forever()` calls it every few seconds:

```python
import asyncio

sweeper = asyncio.create_task(plane.sweep_forever(interval=5.0))
```

Run it in at least one process, for example next to a worker. Several processes may run
it at once. An action outside a workflow that only raises errors, for example because its
own code has a bug, ends as `failed` after `pending_deadline_seconds`.

## Looking at the ledger

```python
--8<-- "examples/write-back/first_action.py:ledger"
```

| Call | What it returns |
|---|---|
| `plane.get(action_id, scope=...)` | One action: state, proposal, diff, policy decision, receipt, attempts, origin. |
| `plane.list_actions(scope=..., state=..., run_id=..., action=...)` | A tenant's actions, newest first. |
| `plane.history(action_id)` | Every stage the action went through, oldest first, with the data of each stage. |
| `plane.resume(action_id)` | Continue an action from the ledger alone. |

The stages of an action that belongs to a run are also written to the run's journal, so
`runtime.trace(run_id).action_stages()` shows them next to the model and tool calls.

## The ledger's hash chain

The ledger's stage log is append-only: database triggers refuse to change or delete an
entry. Someone allowed to drop a trigger can still rewrite it, and without the chain
nothing would show it. With the chain, every stage entry is also linked into its
tenant's hash chain, in the same transaction: a hash of the entry and of the link before
it, made with HMAC-SHA256 and a key kept outside the database. Verifying the chain finds
an entry that was changed, removed other than by a prune, or added by hand, and a link
that was changed or removed.

The chain is off until you turn it on. Give every process that writes actions (workers,
`honeyguide serve`, `honeyguide prune`) the same key in `HONEYGUIDE_LEDGER_KEY`, at least
16 bytes, and run `honeyguide db migrate`, which adds the chain's two tables. In code:

```python
import os

from honeyguide.actions import ActionPlane, LedgerChain

plane = ActionPlane(
    db, registry=actions, connectors={"crm": crm}, ledger_chain=LedgerChain(os.environ["HONEYGUIDE_LEDGER_KEY"])
)
for report in await plane.ledger.verify():
    print(report.tenant_id, report.links, report.ok)
```

[`honeyguide ledger verify`](commands.md#ledger) does the same from a terminal and exits
with 1 when it finds a problem. `honeyguide ledger head` prints where each chain ends;
heads kept somewhere the database's administrators cannot change show a chain that was
rebuilt or cut short since.

- **A process with another key cannot add to the chain**, so its writes fail. A process
  without the chain refuses to prune a tenant that has one.
- **`HONEYGUIDE_LEDGER_CHAIN=on` makes a chain without a key.** Anyone who can write to
  the database can then recompute the hashes after an edit, so verify against heads kept
  outside it.
- **What it covers.** The stage log, where every proposal, decision, approval, write and
  check is recorded, from the moment the chain was turned on. Each action's row in
  `hg_actions`, which says where the action stands now, is not covered.
- **What it costs.** In a benchmark on a local Postgres, about 0.35 ms per stage entry, or
  3 ms for a write of nine entries.

## Connectors

A connector is the adapter to one external system. The plane needs six things from it:

| Member | What it does |
|---|---|
| `capabilities` | Which safety features the target offers. |
| `object_spec(object_type)` | The schema of an object: its fields, which are writable, how far each one's content is trusted. |
| `read`, `query` | Read one record, or find records by field values. Records carry a version. |
| `update(..., expected_version=, idempotency_key=)` | Change fields, on the condition that the record still has that version. |
| `create(..., record_id=, idempotency_key=)` | Create a record. |
| `find_by_idempotency_key(scope, key)` | The receipt of the write that carried a key, if the target remembers it. |

A connector tells the plane what went wrong by the exception it raises:

| Exception | Meaning |
|---|---|
| `VersionConflictError` | The record changed. Nothing was written. |
| `RateLimitedError(retry_after=...)` | The target asked to slow down. Nothing was written. |
| `TransientError` | A failure that may pass. Nothing was written. |
| `PermanentError`, `NotFoundError` | The target rejected the request. Nothing was written. |
| `UncertainOutcomeError`, a timeout, a connection error | The write may or may not have been applied. |

`ConnectorCapabilities` has `conditional_writes`, `idempotency_keys`,
`idempotency_lookup` and `version_kind` (`counter`, `etag`, `timestamp` or `none`). Be
honest in it: the plane relies on what it says.

A connector that also takes calls, writes that leave no record behind such as a tool on an
MCP server, implements `CallConnector`: one more method, `call(scope, operation, arguments,
idempotency_key=)`, whose receipt holds the answer in `output`. The plane governs a call as
it governs any write, but it cannot preview a field-level change or read the result back.
A call whose outcome is unknown goes to a person, unless the target de-duplicates by
idempotency key and can be sent the same call again. `MCPServer` is such a connector; the
[MCP guide](mcp.md) shows it.

A connector that deletes records implements `DeleteConnector`: one more method,
`delete(scope, object_type, record_id, expected_version=, idempotency_key=)`, which
raises `NotFoundError` for a record that does not exist and `VersionConflictError` when
the record no longer has the expected version. [Deletes](#deletes) says what the plane
does with it.

Secrets for a connector come from a `CredentialBroker`, which fetches a credential at
the moment of a call, scoped to the tenant, and caches it until shortly before it
expires. Sources are `StaticCredentials`, `EnvCredentials` and `CallableCredentials` for
a vault of your own. An agent never holds a credential.

### The simulated CRM

`SimulatedCrm` implements the connector contract on the same database Honeyguide uses.
It has leads, users, accounts, contacts and tasks, versions on every record, idempotency
keys, and an audit log of every write it received. It is what the tests and examples of
Honeyguide write to, and a stand-in for your system while you build.

| Call | Use |
|---|---|
| `seed(tenant, object_type, id, fields)`, `seed_many(...)` | Put records in place. |
| `human_edit(tenant, object_type, id, changes)` | Change a record the way a person in the CRM's own screens would. |
| `get(tenant, object_type, id)` | Read a record for an assertion. |
| `writes(tenant, object_type, id)`, `write_count(...)` | The writes that arrived through the connector. |
| `inject(kind, ...)` | Make the next matching calls fail. |

```python
--8<-- "examples/write-back/when_the_target_misbehaves.py:inject"
```

| Fault | What the next call does |
|---|---|
| `transient_error` | Fails with a 503. |
| `rate_limit` | Fails with a 429 and `retry_after`. |
| `permanent_error` | Fails with a 400. |
| `version_conflict` | Refuses the write as if the record had changed. |
| `lost_response` | Applies the write, then times out. |
| `dropped_request` | Times out without applying the write. |
| `partial_failure` | Applies some of the fields and reports success for all of them. |
| `stale_read` | Answers a read with the record's previous version. |
| `latency` | Answers after a delay. |

`inject` takes `times`, and can be aimed at a tenant, an object type, a record or an
operation. Pass `capabilities=` to the constructor to simulate a target with fewer
safety features, and `quota_per_window=` for a request quota.

### Salesforce

`SalesforceConnector` reads and writes sObject records over Salesforce's REST API. It is
the first connector to a real system, and it shows what a connector has to do with the
safety features a target offers.

The connector touches only the object types and fields that you list. A field whose
content people outside the tenant can write, such as the description of a web-to-lead
form, is labelled `EXTERNAL`, and that label travels with the text into the policy
decision about a later write.

```python
--8<-- "packages/honeyguide-actions/tests/test_salesforce.py:objects"
```

Each tenant has its own org. The access token and the URL of the org come from a
credential source, per tenant, at the moment of each call. `SalesforceClientCredentials`
asks the org for them with the OAuth 2.0 client credentials flow. That needs an app in
the org, a connected app or an external client app, with the client credentials flow
turned on and a "Run As" user. Every call runs as that user, with that user's
permissions. `SalesforceOrg.from_environment()` reads the org's My Domain URL and the
app's consumer key and secret from `SALESFORCE_DOMAIN`, `SALESFORCE_CLIENT_ID` and
`SALESFORCE_CLIENT_SECRET`.

```python
--8<-- "packages/honeyguide-actions/tests/test_salesforce.py:setup"
```

For one org per tenant, give `SalesforceClientCredentials` a mapping from tenant to
`SalesforceOrg`. A tenant that is not in it gets no token, and its actions fail.
Salesforce does not say when a token expires, so a token is used until Salesforce
refuses it, and then the source asks for a new one. `lifetime=` (in seconds) asks for a
new one sooner. Any other credential source works as well, such as a function that reads
tokens from your vault, if its credential holds the access token and has the org's URL
in `attributes["instance_url"]`.

An action names the connector, and the plane is given the connector under that name:

```python
--8<-- "packages/honeyguide-actions/tests/test_salesforce.py:action"
```

```python
--8<-- "packages/honeyguide-actions/tests/test_salesforce.py:plane"
```

What the connector does with what the REST API offers:

- **Conditional updates.** An update carries `If-Unmodified-Since` with the record's
  `LastModifiedDate` as it was when the change was previewed. Salesforce answers 412 when
  the record changed in the meantime, and the plane previews the change again. HTTP
  dates have a resolution of one second, so an edit in the same second as the read is
  not seen by the condition. The plane reads every write back for that reason.
- **Writes that happen once.** Salesforce has no idempotency keys of its own. With
  `key_field`, the API name of a custom text field that is unique and an external ID,
  the connector stamps every write with the key of its action. A create that is sent
  twice is refused by the unique field and answered with the first record. A write whose
  response was lost is looked up by its key and not sent again. Without `key_field` the
  connector says in its capabilities that it has no idempotency keys, and the plane
  falls back to comparing field values.
- **The org's API allowance.** Every response of Salesforce reports how many API calls
  the org has used today. `connector.usage[tenant_id]` holds the latest figures, and
  with `max_api_usage` the connector stops sending once that share is used, which leaves
  the rest to people and to other integrations. The plane treats that like a rate limit
  and tries again later. Until the share falls again, one request goes out every
  `retry_after` seconds, because only an answer of Salesforce says how much is used by now.
- **Expired tokens.** After a 401 the connector asks the credential source for a fresh
  token and sends the request once more.
- **Deletes.** Salesforce takes no condition on a `DELETE`, so the connector reads the
  record's `LastModifiedDate` right before it deletes. A record that changed since the
  preview is a version conflict, and the delete is previewed and decided again. An edit
  made between that read and the delete is not seen.

How the answers of Salesforce reach the plane:

| Salesforce answers | The plane sees | What happens |
|---|---|---|
| 412 to a conditional update | `VersionConflictError` | The change is previewed and decided again on the new record. |
| `REQUEST_LIMIT_EXCEEDED`, or 429 | `RateLimitedError` | The action waits and is sent again. |
| `UNABLE_TO_LOCK_ROW`, `SERVER_UNAVAILABLE`, `REQUEST_RUNNING_TOO_LONG`, or 503 | `TransientError` | The write is retried with backoff. |
| 500 or 502 to a write, or no answer to a write | `UncertainOutcomeError` | The plane looks the write up before it sends anything again. |
| 404, `NOT_FOUND`, `ENTITY_IS_DELETED` | `NotFoundError` | The action fails. |
| Any other refusal, such as a validation rule | `PermanentError` with Salesforce's message | The action fails with that reason. |
| The token endpoint refuses the app, such as after its secret changed | `PermanentError` with Salesforce's reason | The action fails with that reason. Nothing was sent to the org. |
| No answer from the token endpoint, or a 5xx | `TransientError` | The write is retried with backoff. |

`await connector.describe(scope, "Lead", external=["Description"])` builds the schema of
an object from the org's own description of it, and `connector.add_object(spec)` adds it.
Salesforce cannot say which fields outsiders can write, so name them in `external`.

| Setting | Default | Meaning |
|---|---|---|
| `objects` | required | The schema of every object type the connector may touch. |
| `key_field` | none | The field that holds the write's key: one name for every object, or a mapping from object type to field. |
| `credential` | `salesforce` | The name the credential source is asked for. |
| `instance_url` | from the credential | The URL of the org, for a deployment with one org. It has to be an `https` URL. |
| `api_version` | `v68.0` | The version of the REST API. |
| `version_field` | `LastModifiedDate` | The field that serves as the record's version. |
| `max_api_usage` | none | The share of the org's daily API allowance at which the connector stops sending. |
| `retry_after` | 60 | Seconds to wait after a rate limit that names no time, and between two requests once `max_api_usage` is reached. |
| `timeout` | 30 | Seconds before a request is abandoned. |

The connector is tested against a mocked org that answers the way Salesforce's REST API
documentation describes: sObject rows, conditional request headers, the query resource,
the limit header, the token endpoint and the error responses. It has not been run
against a live org yet. `tests/live/test_live_salesforce.py` runs it against a sandbox
of yours: it gets a token, creates a Lead twice with one key, makes a conditional update
and a stale one, writes through the action plane, and deletes the Leads again. How to set
the sandbox up is at the top of that file. The connector reads and writes single records:
the composite and bulk APIs are not used, so an action with several writes sends one
request per write.

## Settings

`ActionPlane(..., settings=PlaneSettings(...))`:

| Setting | Default | Meaning |
|---|---|---|
| `max_attempts` | 4 | How many times a write is sent before the action fails. |
| `max_conflicts` | 3 | How often the record may change underneath an action. |
| `claim_seconds` | 30 | How long a worker owns a write in flight. Must be longer than `write_timeout`. |
| `write_timeout` | 20 | Seconds before a write is abandoned and its outcome found out. With `None` a write may take as long as it takes, and its worker renews the claim. |
| `read_timeout` | 20 | Seconds before a read, or the question whether a write was made, is abandoned. `None` for no limit. |
| `pending_deadline_seconds` | 900 | How long an action may wait on throttles, an open breaker or failing reads, and how long housekeeping goes on trying one that only raises errors. |
| `orphan_seconds` | 300 | How long an action of a run may sit untouched before housekeeping checks on it. |
| `rate_limit_backoff` | 30 | The wait after a rate-limit answer that names no time. |
| `retry` | 1 s, doubling, up to 60 s | The backoff between attempts after a transient error. A `RetryPolicy`; only its delays are used, the number of attempts is `max_attempts`. |
| `read_retry` | 3 quick attempts | How reads of the target are retried. A `RetryPolicy`. |
| `blast_radius`, `tenant_blast_radius` | no caps | Caps on records changed. |
| `default_approvers` | `role:approver` | Who approves when nobody else is named. |
| `approval_timeout` | 86400 | Seconds an approval request waits. |
| `approval_binding` | `"version"` | How strictly an approval is bound to the record. |
| `allow_self_approval` | `False` | Whether the requester may approve their own change. |
| `shadow`, `shadow_tenants` | off | Shadow mode. |
| `writes_in_eval` | `False` | Let evaluation and replay runs write to connectors that are not simulated. |
| `verify` | `True` | Read every write back. |
| `writes_per_second` | no limit | Rate limit per connector, per process. |
| `breaker` | 5 failures, 30 s | The circuit breaker's configuration. |

## Limits

- **One connector to a system of record.** The [Salesforce connector](#salesforce) is
  tested against a mocked org on every commit, and against a sandbox by a live test that
  needs the sandbox's secrets. For any other system you implement the six members above,
  or reach it through an [MCP server's tools](mcp.md), which the plane cannot read back.
- **Several writes are not atomic.** An action with several writes makes them one after
  the other. A write that is refused leaves the earlier ones in place, and only updates
  can be compensated.
- **A target with no safety features can be written twice.** If the target has neither
  conditional writes nor idempotency keys, a worker that stalls for longer than
  `claim_seconds` in the middle of a write and then wakes up can send the same values a
  second time. Reconciliation by field values still prevents the common case, a crash.
- **Field values can mislead on a target without idempotency keys.** After a lost
  response the plane decides from the record's field values whether its write arrived.
  If the write arrived and someone then set the fields back to exactly their old values,
  the record looks untouched. The plane then makes the change again, after a fresh
  preview and a fresh policy decision. With idempotency keys this cannot happen.
- **`needs_human` is part of the design.** On a target without idempotency keys there
  are outcomes that no program can find out. The plane stops there on purpose.
- **The rate limit and the circuit breaker are per process.** Kill switches and
  blast-radius caps are in the database and hold across processes.
- **Approvals are decided through the HTTP API, its page or Slack**, as
  [HTTP API and approvals](server.md#decide-approvals) shows, or with
  [`honeyguide approvals`](commands.md#approvals) from a terminal.
