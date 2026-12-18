# Safe actions

**Goal:** a workflow that changes a record in a CRM: once, within the action's rules, and
with a person's approval where policy asks for one.
**Target time:** 15 minutes.
**You need:** Honeyguide [installed from the repository](../getting-started/installation.md).
The examples write to the simulated CRM that ships with Honeyguide.

An agent that only reads is easy to run. One that changes a CRM or a billing system must
not write twice after a crash, and must not write what nobody would have approved. In
Honeyguide a node or an agent *proposes* a typed action, and the action plane checks it,
asks policy, and writes.

## Declare an action

An action is declared once, with the fields it may touch and the rules it has to keep:

```python title="examples/write-back/first_action.py"
--8<-- "examples/write-back/first_action.py:actions"
```

## Propose it from a node

A node proposes the action and gets a result back:

```python
--8<-- "examples/write-back/first_action.py:node"
```

```bash
uv run python examples/write-back/first_action.py
```

```text
--8<-- "examples/write-back/expected/first_action.txt"
```

## What happened

The first run changed the record and left nine stages in the ledger: the proposal was
validated, the plane worked out the exact change (`OwnerId: None -> 'u1'`), policy
decided, the write was reserved under an idempotency key, sent, and read back to verify
it.

The same proposal again changed nothing: the record already had those values. An owner
who has left the company was refused by the action's own rule, before anything was
written. The node got a result in both cases, not an exception, so it can route on the
outcome.

An agent proposes an action the same way: list the action's name in `Agent(actions=[...])`
and the model sees it as a tool.

## When policy asks a person

The default policy asks a person to approve a high-risk action. This one moves a lead to
another sales region:

```python title="examples/write-back/approve_a_change.py"
--8<-- "examples/write-back/approve_a_change.py:action"
```

The run parks until the person decides. The approval names the exact change, the reason
policy gave, and the agent's own reason:

```python
--8<-- "examples/write-back/approve_a_change.py:decide"
```

```bash
uv run python examples/write-back/approve_a_change.py
```

```text
--8<-- "examples/write-back/expected/approve_a_change.txt"
```

In the second scenario someone edits the lead while the approval waits. The approved
change no longer describes what would happen, so nothing is written, and the person is
asked again about the change as it now stands. The lead is written once.

## After a crash

A write that was in flight when its worker died is not simply sent again. The plane looks
up what the target did with the idempotency key, or compares the record with the
intended change, and continues from what it finds. This script kills a worker in the
middle of a write, once before the CRM received it and once after:

```bash
uv run python examples/write-back/crash_during_a_write.py
```

```text
--8<-- "examples/write-back/expected/crash_during_a_write.txt"
```

In both scenarios the CRM received the write once. When neither the idempotency key nor
the record can tell what happened, the action ends as `needs_human` for an operator
instead of guessing.

## Next

- [Governed write-back](../guides/write-back.md) covers policy in Python, Open Policy
  Agent and Cedar, who may approve, guards and kill switches, reconciliation, and how to
  connect a system of your own.
- [Memory and retrieval](memory.md): give a workflow something to read.
