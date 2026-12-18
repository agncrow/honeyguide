# Testing examples

Run the commands from the repository root after
[installing Honeyguide](../getting-started/installation.md#install). None of them needs a
database server or an API key.

`examples/testing/test_invoice_workflow.py` tests one workflow four ways: a normal run,
a run that waits a week, a run whose worker dies, and one node on its own.

`examples/testing/test_lead_actions.py` tests governed writes: what is written and what
is refused, a change that waits for a person, a target that loses a response or asks to
slow down, and a worker that dies right after the write.

`examples/testing/test_memory.py` tests a workflow that reads and writes memory: what a
node may read, a note with an injected instruction, and a worker that dies during the
write.

`examples/testing/test_routing.py` tests a workflow whose model calls go through the
router: which model answered, a model that is down, an answer that does not fit the
schema, a rate limit that pauses the run, and a tenant that has used up its budget.

The [testing guide](../guides/testing.md) walks through all four.

```bash
uv run pytest examples/testing
```
