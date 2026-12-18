# Crash recovery

**Goal:** see a run survive the death of the process that executes it.
**Target time:** 10 minutes.
**You need:** Honeyguide [installed from the repository](../getting-started/installation.md).

The journal is what lets a run outlive its worker. This example proves it by killing a
worker for real: it starts a child process that executes a workflow, kills that process
part of the way through, and lets a second worker finish the run.

## Run it

```bash
uv run python examples/quickstart/crash_and_resume.py
```

```text
--8<-- "examples/quickstart/expected/crash_and_resume.txt"
```

The workflow has two steps, `reserve_stock` and `email_customer`. The script runs it twice
and kills the first worker at a different moment each time.

## What happened

In the first scenario the worker dies *after* the result of `reserve_stock` reached the
journal. The second worker reads the journal, sees that the step is done, and continues
with `email_customer`. Stock is reserved once.

In the second scenario the worker dies after `reserve_stock` did its work but *before*
the result reached the journal. Nobody can know whether the work was done, so the second
worker runs the step again. Stock is reserved twice.

That second scenario is the honest limit of a durable step: it runs *at least* once. Two
rules follow from it.

1. Make steps idempotent, so that running one twice is harmless.
2. Do not write to a system of record from a step. That is the job of governed
   write-back, which gives a write an idempotency key and reconciles an unknown outcome
   before it tries again. [Safe actions](safe-actions.md) shows it.

## The code

The full script is `examples/quickstart/crash_and_resume.py`. The part that matters is
that neither worker contains recovery code:

```python
--8<-- "examples/quickstart/crash_and_resume.py:workers"
```

The second worker waits until the dead worker's lease on the run has expired, claims the
run, executes the interrupted node again from its beginning, and answers every call that
had completed from the journal. The
[guarantees](../architecture/guarantees.md) list what holds after a crash at each point
of a run.

## Next

- [Human in the loop](human-in-the-loop.md): a run that waits for days.
- [Testing](../guides/testing.md#killing-the-worker) shows how to test your own workflow with a
  killed worker.
