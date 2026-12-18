# Human-in-the-loop

**Goal:** a run that waits for a person's answer, for up to three days, and routes on it.
**Target time:** 10 minutes.
**You need:** Honeyguide [installed from the repository](../getting-started/installation.md).

A run can wait for hours or days. While it waits it is a row in the database: no worker
and no process is held, and the wait survives restarts and deployments.

## The workflow

A refund is reviewed by a person before it is paid.

```python title="examples/quickstart/wait_for_a_person.py"
--8<-- "examples/quickstart/wait_for_a_person.py"
```

## Run it

```bash
uv run python examples/quickstart/wait_for_a_person.py
```

```text
--8<-- "examples/quickstart/expected/wait_for_a_person.txt"
```

## What happened

`ctx.wait_signal("review", timeout=THREE_DAYS)` pauses the run. Its status becomes
`waiting`, and the worker is free for other runs.

`runtime.signal` delivers the answer. Any process that reaches the database can send it,
for example the web handler behind a review screen. A signal that arrives before the run
waits for it is kept, and delivered when the run gets there.

The signal makes the run runnable again. In production a worker picks it up. The script
has no worker, so it continues the run in its own process with `runtime.drive`.

If nobody answers in three days, `wait_signal` returns `None`, the node returns
`Escalate`, and the run ends in the `escalated` state instead of waiting forever.

After the review, a conditional edge reads `decision` from the state and picks `pay` or
`decline`.

## From the command line

In an application, an operator can answer such a wait from a terminal. With the
database named as the [CLI reference](../guides/commands.md#setup) describes:

```bash
honeyguide runs list --tenant acme --status waiting
honeyguide signal <run id> review --payload '{"approved": true, "by": "dana"}' --tenant acme
```

## Approval of a change is different

A signal carries any answer. When the person's answer is the approval of a change to a
record in another system, use a governed action instead: the person then approves the
exact change, field by field, and the approval is void when the record has changed in the
meantime. [Safe actions](safe-actions.md) shows it.

## Next

- [Safe actions](safe-actions.md): change a record in another system.
- [Durable workflows](../guides/workflows.md#timers-and-signals) covers timers and
  signals in full.
