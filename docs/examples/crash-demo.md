# Crash demo

A worker process is killed with `kill -9` in the middle of a refund, and a second worker
finishes the run. The payments API makes the refund once, and the model is not called
again.

![A worker is killed in the middle of a refund, and a second worker finishes the run](../assets/crash-demo.gif)

## Run it

The demo is one file. It runs after `pip install`, without a clone, a database server or
an API key:

```bash
pip install honeyguide
curl -O https://raw.githubusercontent.com/agncrow/honeyguide/main/examples/crash-demo/crash_demo.py
python crash_demo.py
```

From a clone of the repository, after
[installing Honeyguide](../getting-started/installation.md#install):

```bash
uv run python examples/crash-demo/crash_demo.py
```

It takes about four seconds and prints:

```text
--8<-- "examples/crash-demo/expected/crash_demo.txt"
```

## What happens

A support agent reads the ticket, looks the order up with a tool and decides to refund
$42.50. The next node proposes a `payments.refund` action, and the action plane sends it
to the payments API with the action's idempotency key. The payments API in the demo makes
the refund at once and answers two seconds later, as a slow network would.

Worker 1 is killed in those two seconds. That is the worst moment for a crash: the money
has moved, and nothing on the worker's side knows it. Code that simply sent the refund
again, without the same idempotency key, would refund the customer twice.

Worker 2 starts at once, but it cannot take the run while worker 1's lease on it is
valid. When the lease runs out, it claims the run and resumes it from the journal. The
triage was committed to the journal before the crash, so worker 2 starts at the refund
node, and it makes neither model call nor the tool call again.

The refund action is still claimed by the dead worker, as executing. Worker 2 waits for
that claim to expire and then reconciles: it asks the payments API whether a write with
the action's idempotency key exists, instead of sending the refund again. The answer is
yes, so the action is recorded as applied and the run goes on to email the customer.

The lines about what the workers did are read from durable records, not printed by the
workers: the run's journal, and the payments API's own log of the writes it received.
The last two lines count from those records. Only the lines that start or kill a process
come from the script itself.

## The code

The application has no code for recovery. It is a workflow with an agent, an action and
a step:

```python
--8<-- "examples/crash-demo/crash_demo.py:app"
```

Each worker is an ordinary Honeyguide worker on a shared database. The settings shorten
the lease on a run and the claim on a write to a few seconds so that the demo is quick;
the defaults are 30 seconds.

```python
--8<-- "examples/crash-demo/crash_demo.py:runtime"
```

The rest of the script starts the two worker processes, kills the first one when the
payments API has made the refund, and prints what the records say.

??? example "The whole script"

    ```python
    --8<-- "examples/crash-demo/crash_demo.py"
    ```

## What the demo does not show

- The model is scripted, so the run is the same every time. [First agent](../getting-started/first-agent.md)
  shows the same kind of agent on a real model.
- The payments API is the [simulated CRM](../guides/write-back.md#the-simulated-crm) with a
  refund object, slowed down on purpose. It can look a write up by its idempotency key,
  which makes the answer exact. [Reconciliation](../guides/write-back.md#reconciliation)
  says what the plane does with targets that cannot.
- Both workers run on one machine and share a SQLite file. In production they run on
  separate machines against Postgres; see [workers and scaling](../deployment/workers.md).

## Next

- [Crash recovery](../tutorials/crash-recovery.md) kills a worker on both sides of a step
  and shows why a step runs at least once.
- [A crash during a write](write-back.md#a-crash-during-a-write) kills a worker before and
  after a write to the simulated CRM.
- The [reliability guarantees](../architecture/guarantees.md) list what holds after a crash
  at each point of a run.
