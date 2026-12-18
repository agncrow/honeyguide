# Testing

A durable workflow has behaviour that ordinary unit tests do not reach: it waits for
days, it is resumed by a different process, and it has to do the right thing when a
worker dies between two lines of code. Honeyguide ships test helpers for all three, so
that these cases are tests you run on every commit and not things you find out in
production.

The examples on this page are one file in the repository,
`examples/testing/test_invoice_workflow.py`, and they run in Honeyguide's own CI.

## Setup

The helpers are pytest plugins. Enable them in your `conftest.py`:

```python
pytest_plugins = ["honeyguide.core.testing", "honeyguide.runtime.testing"]
```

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

Every test that uses `runtime` or `db` runs on SQLite. If the environment variable
`HONEYGUIDE_TEST_PG_DSN` holds a Postgres URL, the same test runs a second time on
Postgres, in a schema of its own that is dropped afterwards.

## The workflow under test

The workflow sends an invoice, waits up to a week for the payment, and sends a reminder
if the payment does not arrive.

```python
--8 < --"examples/testing/test_invoice_workflow.py:workflow"
```

`outbox` is a plain list that stands in for the email service, so that a test can see
what was sent.

## A run from start to end

`runtime.run` starts a run and executes it in the test process until it ends or has to
wait. `runtime.drive` continues it.

```python
--8 < --"examples/testing/test_invoice_workflow.py:run"
```

## Making time pass

The runtime in tests uses a fake clock. A workflow that waits a week is tested in
milliseconds:

```python
--8 < --"examples/testing/test_invoice_workflow.py:clock"
```

## Killing the worker

The runtime has named *crash points* at the places where a failure matters, for example
between a call and its journal entry. `crash_at` arms one. When the run reaches it, the
test sees a `SimulatedCrash`, and the run is left exactly as a killed worker would leave
it: leased, half done, with whatever had reached the journal.

`resume_after_crash` then lets that lease expire and executes the run again, the way
another worker would.

```python
--8 < --"examples/testing/test_invoice_workflow.py:crash"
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

The same crash points can kill a real process. Set the environment variable
`HONEYGUIDE_CRASHPOINT` to a crash point's name and the process exits at that point
without any cleanup, like `kill -9`. `examples/quickstart/crash_and_resume.py` does this.

## One node on its own

`LocalContext` is an in-memory context. With it a node is an ordinary async function
that you call directly, with no runtime and no database.

```python
--8 < --"examples/testing/test_invoice_workflow.py:node"
```

`LocalContext` takes the things a node may need: `signals`, a `model`, a `handoff`, a
`clock`. It records what the node did in `ctx.effects`.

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
recorded runs can be kept as files next to the tests.
