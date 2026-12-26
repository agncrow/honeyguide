# Testing

A durable workflow has behaviour that ordinary unit tests do not reach: it waits for
days, it is resumed by a different process, and it has to do the right thing when a
worker dies between two lines of code. Honeyguide ships test helpers for all three, so
that these cases are tests you run on every commit and not things you find out in
production.

The examples on this page are four files in the repository,
`examples/testing/test_invoice_workflow.py`, `examples/testing/test_lead_actions.py`,
`examples/testing/test_memory.py` and `examples/testing/test_routing.py`, and they run in
Honeyguide's own CI.

## Setup

The helpers are pytest plugins. Enable them in your `conftest.py`:

```python
pytest_plugins = [
    "honeyguide.core.testing",
    "honeyguide.runtime.testing",
    "honeyguide.actions.testing",
    "honeyguide.context.testing",
    "honeyguide.routing.testing",
]
```

The third plugin is only needed for [tests of governed writes](#testing-governed-writes),
the fourth for [tests of memory](#testing-memory) and the fifth for
[tests of model routing](#testing-model-routing).

They need `pytest` and `pytest-asyncio`, with `asyncio_mode = "auto"` in your pytest
configuration:

```toml
[tool.pytest.ini_options]
asyncio_mode = "auto"
```

The plugins provide these fixtures:

| Fixture | What it is |
|---|---|
| `runtime` | A `Runtime` on an empty database with its schema created, driven by a fake clock. |
| `fake_clock` | The clock of that runtime. Advance it to make time pass. |
| `db` | An empty, isolated database. |
| `scope` | A scope for the tenant `tenant-a`. |
| `crm` | An empty simulated CRM on that database and clock, from `honeyguide.actions.testing`. |
| `memory` | An empty `Memory` on that database and clock, from `honeyguide.context.testing`. |
| `routing_db` | The `db` fixture with the router's tables created, from `honeyguide.routing.testing`. |

Every test that uses `runtime` or `db` runs on SQLite. If the environment variable
`HONEYGUIDE_TEST_PG_DSN` holds a Postgres URL, the same test runs a second time on
Postgres, in a schema of its own that is dropped afterwards.

## The workflow under test

The workflow sends an invoice, waits up to a week for the payment, and sends a reminder
if the payment does not arrive.

```python
--8<-- "examples/testing/test_invoice_workflow.py:workflow"
```

`outbox` is a plain list that stands in for the email service, so that a test can see
what was sent.

## A run from start to end

`runtime.run` starts a run and executes it in the test process until it ends or has to
wait. `runtime.drive` continues it.

```python
--8<-- "examples/testing/test_invoice_workflow.py:run"
```

## Making time pass

The runtime in tests uses a fake clock. A workflow that waits a week is tested in
milliseconds:

```python
--8<-- "examples/testing/test_invoice_workflow.py:clock"
```

## Killing the worker

The runtime has named *crash points* at the places where a failure matters, for example
between a call and its journal entry. `crash_at` arms one. When the run reaches it, the
test sees a `SimulatedCrash`, and the run is left exactly as a killed worker would leave
it: leased, half done, with whatever had reached the journal.

`resume_after_crash` then lets that lease expire and executes the run again, the way
another worker would.

```python
--8<-- "examples/testing/test_invoice_workflow.py:crash"
```

The crash points of the runtime:

| Crash point | The worker dies |
|---|---|
| `runtime.after_call_started` | after a call was journaled as started, before it ran |
| `runtime.after_call_executed` | after a call ran, before its result was journaled |
| `runtime.after_call_completed` | after the result of a call was journaled |
| `runtime.after_node_completed` | after a node finished, before its step was committed |
| `runtime.before_superstep_commit` | before a step's checkpoint is written |
| `runtime.after_superstep_commit` | after a step's checkpoint was written |

`crash_at(name, on_hit=2)` crashes the second time the point is reached.

A test with `runtime.after_call_executed` shows what your workflow does when a step runs
twice. That is the test that tells you whether a step is really idempotent.

### Killing a real process

`crash_at` raises an exception inside the test process. The same crash points can kill a
real process, which is the harder test: the operating system closes the connections in
the middle of whatever was going on, nothing is cleaned up, and the process that takes
over knows nothing of the first one.

Set the environment variable `HONEYGUIDE_CRASHPOINT` to a crash point's name, and the
process exits at that point with exit code 137, without any cleanup, like `kill -9`.
`runtime.after_call_completed:3` dies the third time the point is reached, and several
points can be given with commas between them.

```bash
HONEYGUIDE_CRASHPOINT=actions.after_write python my_worker.py   # dies right after the write
python my_worker.py                                             # takes the run over
```

Such a test has two parts. A worker script starts the run with an idempotency key, so
that a second process finds the run of the first, drives it, and prints what it found at
the end. The test starts the script with the variable set, checks that it died with exit
code 137, starts it again without the variable, and compares the report with that of a
run nobody disturbed.

Use short leases in such a test. A dead worker keeps its run for the length of a lease
(`RuntimeSettings(lease_seconds=...)`) and its write for the length of a claim
(`PlaneSettings(claim_seconds=...)`), and the process that takes over has to wait that
long.

`examples/quickstart/crash_and_resume.py` and
`examples/write-back/crash_during_a_write.py` are two small scripts of this kind.
Honeyguide's own suite does it for the
[reference application](../examples/lead-assignment.md): `tests/crash_worker.py`
and `tests/test_crash_in_processes.py` kill a worker at each of the 55 places where the
run of one lead passes a crash point, around an approved write, together with a failing
target, and seven times in a row on the same run. Afterwards the run has the result of
an undisturbed one, the CRM has each write once, nobody was asked twice for an approval,
and no model call that the journal had recorded was made again.

## One node on its own

`LocalContext` is an in-memory context. With it a node is an ordinary async function
that you call directly, with no runtime and no database. A
[plain node](workflows.md#plain-functions) gets `SyncContext(LocalContext(...))`.

```python
--8<-- "examples/testing/test_invoice_workflow.py:node"
```

`LocalContext` takes the things a node may need: `signals`, a `model`, a `handoff`, a
`clock`, and `model_hooks` such as [`RedactPII`](agents.md#hooks-around-model-calls). It
records what the node did in `ctx.effects`. Calls behave as they do in a run: results pass
through JSON, and a step or a tool that raises reaches the node as `CallFailedError`, with
the error it raised in `error_type` and in the message. It does not retry.

## Agents

Use `ScriptedModel` wherever a test would otherwise call a real model. It answers from a
list and records every request it received in `model.calls`.

```python
from honeyguide.core import ModelResponse
from honeyguide.core.testing import ScriptedModel, tool_call
from honeyguide.runtime import Runtime


async def test_triage(db, fake_clock):
    model = ScriptedModel(
        [
            ModelResponse(tool_calls=[tool_call("order_status", {"order_id": "A-100"})]),
            {"category": "billing", "priority": "urgent", "reply": "We will refund one charge."},
        ]
    )
    runtime = Runtime(db, clock=fake_clock, model=model)
    await runtime.migrate()
    runtime.register(build_graph())

    record = await runtime.run("support", {"ticket": "I was charged twice."}, scope=SCOPE)

    assert record.result["triage"]["category"] == "billing"
    assert len(model.calls) == 2
```

Instead of a list, `ScriptedModel` also takes a function from the request to the
response, for a test that needs the answer to depend on the prompt.

## Testing governed writes

A write to another system is the part of an agent that most needs tests, and the part
that is hardest to test against the real thing. The action plane and the simulated CRM
both run on the test database and the fake clock, so a test can say exactly what was
written, what was refused, what waits for a person, and what happens when the target
fails or the worker dies. The [safe actions guide](write-back.md) explains the behaviour
these tests check.

The tests in this section are `examples/testing/test_lead_actions.py`. They use a plane
without a runtime, which keeps them small. The same assertions work on a run.

```python
--8<-- "examples/testing/test_lead_actions.py:fixtures"
```

### What was written

`crm.get` reads a record directly, and `crm.write_count` counts the writes that arrived
through the connector. Records put in place with `crm.seed` do not count.

```python
--8<-- "examples/testing/test_lead_actions.py:outcomes"
```

### Approval

`approver(tenant, user, *roles)` builds the scope of a person who may approve. Without
roles the person has the role `approver`, which is who the default policy asks.

```python
--8<-- "examples/testing/test_lead_actions.py:approval"
```

Nothing drives an action that was proposed outside a run, so the test calls
`plane.tick()` after the decision. In a workflow test the decision wakes the run, and
`await runtime.drive(run_id)` continues it.

### A target that fails

`crm.inject` makes the next matching call fail in a chosen way. The
[list of faults](write-back.md#the-simulated-crm) is in the safe actions guide.

```python
--8<-- "examples/testing/test_lead_actions.py:faults"
```

### A worker that dies during a write

The action plane has crash points of its own, on both sides of the write:

| Crash point | The worker dies |
|---|---|
| `actions.after_reserve` | after the action reserved its place, before the write is claimed |
| `actions.before_write` | after the write was claimed in the ledger, before it is sent |
| `actions.after_write` | after the target applied the write, before the ledger knows |
| `actions.after_ledger_written` | after the ledger recorded the write, before it is verified |
| `runtime.after_action_submitted` | in a run, after the plane answered and before the run recorded the answer |

In an action that [writes several records](write-back.md#several-writes-in-one-action),
`actions.before_write` and `actions.after_write` are reached once for each write, so
`crash_at("actions.after_write", on_hit=2)` kills the worker right after the second write.
`actions.after_ledger_written` is reached once, after the last.

```python
--8<-- "examples/testing/test_lead_actions.py:crash"
```

The dead worker's claim on the write has to expire before anyone else may touch it. That
is the 31 seconds the test lets pass. Then the plane finds out whether the write
happened, and does not send it again.

## Testing memory

The `memory` fixture is a real `Memory` on the test database, with the embedder that
needs no model. Nothing is mocked, so a test sees the same access filters, the same write
policy and the same versions as production. The [memory guide](memory.md) explains the
behaviour these tests check.

The tests in this section are `examples/testing/test_memory.py`. The workflow under test
looks up what is known about a customer and stores a note:

```python
--8<-- "examples/testing/test_memory.py:workflow"
```

The `runtime` fixture has no memory. A test that runs a workflow builds a runtime with
the `memory` fixture:

```python
--8<-- "examples/testing/test_memory.py:fixtures"
```

### One node

`LocalContext(memory=memory)` gives a node real retrieval without a runtime. The scope
decides what the node may read:

```python
--8<-- "examples/testing/test_memory.py:node"
```

### What was stored

`memory_admin(tenant)` builds the scope of a person who may list, review and erase.
With it a test reads what a run stored, including what was held back:

```python
--8<-- "examples/testing/test_memory.py:run"
```

### A worker that dies during a memory write

A write to memory carries the run, the node visit and the call that made it. The step
that runs again after a crash is recognised, and the note is stored once:

```python
--8<-- "examples/testing/test_memory.py:crash"
```

## Testing model routing

`mock_router` builds a real [router](routing.md) over one scripted provider. The catalog,
the policy, the fallback chain, the budgets and the checks on the answer are the ones
production uses. Only the provider is a stand-in: a test says what each model answers,
how long it takes and when it fails, and no call leaves the process.

The tests in this section are `examples/testing/test_routing.py`. The workflow under test
sorts a support ticket and drafts a reply, with one model call in each node:

```python
--8<-- "examples/testing/test_routing.py:workflow"
```

`mock_router` takes the models and returns the router and its provider. A model is given
as its id, as a table of catalog fields or as a `ModelSpec`, and further keyword arguments
go to the `Router`. The helper below builds a runtime on such a router, and makes both
models answer every request with a function:

```python
--8<-- "examples/testing/test_routing.py:fixtures"
```

A model with nothing scripted also answers: with a short text that names the model, or
with the smallest value that fits the schema of the request. Script an answer when the
test depends on it.

### One node

`LocalContext(model=router)` gives a node a routed model call without a runtime.
`provider.reply` queues the next answer of one model, and `provider.calls` holds every
call the provider received, with the request as the router sent it:

```python
--8<-- "examples/testing/test_routing.py:node"
```

### Which model answered

Both models may serve both calls, and the cheaper one scores higher, so it answers. The
other one is never asked:

```python
--8<-- "examples/testing/test_routing.py:run"
```

### Models that fail

`provider.fail` makes the next calls to a model raise an error; `times=None` means every
call until `provider.recover`. The trace of the run holds what the router tried, so a
test can check the fallback and not only the result:

```python
--8<-- "examples/testing/test_routing.py:failure"
```

The last test has every model rate limited for a minute. That is longer than the runtime
waits inside a step, so the run is paused in the database, and `drive` finishes it once
the clock has passed the wait. [When a model fails](routing.md#when-a-model-fails) and
[On the runtime](routing.md#on-the-runtime) describe the behaviour these tests check.

To test a timeout or a hedged call, use `provider.hold(model)`: calls to that model hang
until `provider.release(model)`. The router's timeouts are real time, so give the task a
short `timeout_seconds` in the test's policy.

### Budgets

A budget needs a ledger of what was spent. `routing_db` is the test database with the
router's tables, so a test can use the ledger that production shares between workers,
`DbSpendLedger`, and write earlier spending into it:

```python
--8<-- "examples/testing/test_routing.py:budget"
```

A run that meets a used-up budget ends as `STOPPED`, not as `FAILED`, and no model was
called. See [Budgets](routing.md#budgets).

## Replaying recorded runs

A recorded trace is a regression test for workflow code: replay it against the new code
and compare. See [Replay](workflows.md#replay).

```python
replay = RecordedReplay(recorded_trace)
record = await runtime.run("support", recorded_trace.run.input, scope=SCOPE, mode="replay", replay=replay)

assert record.status is RunStatus.COMPLETED
assert recorded_trace.first_divergence(await runtime.trace(record.run_id)) is None
```

A trace is saved with `trace.to_json()` and loaded with `Trace.from_json(text)`, so
recorded runs can be kept as files next to the tests. `honeyguide replay TRACE` does the
same from a terminal and ends with exit code 1 when the replay differs, and an
[eval suite of recorded runs](evals.md#recorded-runs-as-cases) replays many of them and
says which differ and where.

## Eval suites in a test

A unit test asserts one run. An [eval suite](evals.md) runs many cases, several times
each, and a gate decides whether the pass rates are still good enough. A suite is run
from pytest with `run_suite`, and `assert_gate` fails the test when the gate refuses the
result. These are the tests of the reference application's three suites:

```python
--8<-- "examples/lead-assignment/tests/test_lead_assignment.py:suites"
```

`clock=FakeClock` gives every attempt a fake clock of its own, which a case moves with
`advance` events while its run waits. `assert_gate(result, baseline)` compares with a baseline file,
and without one every attempt has to pass unless the policy sets a minimum pass rate.
The failure message lists the gate's reasons and the table of the cases.

`honeyguide.evals.testing` is a pytest plugin too. It provides the fixture
`review_queue`, a review queue on the test database, for suites with checks that ask a
person.

```python
pytest_plugins = ["honeyguide.core.testing", "honeyguide.evals.testing"]
```
