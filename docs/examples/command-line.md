# A small application for the command line

Run the commands from the repository root after
[installing Honeyguide](../getting-started/installation.md#install). None of them needs a
database server or an API key.

`examples/commands/refunds.py` is the smallest application the `honeyguide` command can
run: a workflow, and a function that takes the opened database and returns a runtime
with the workflow registered. A refund waits for a person's review and is then paid by a
payment service that can be down.

??? example "Source"

    ```python
    --8<-- "examples/commands/refunds.py"
    ```

```bash
cd examples/commands
export HONEYGUIDE_APP=refunds:build_app
export HONEYGUIDE_DATABASE_URL=sqlite:///refunds.db
uv run honeyguide db migrate
uv run honeyguide run refund --tenant acme --input '{"order_id": "A-100", "amount": 120}'
uv run honeyguide worker --once
uv run honeyguide runs list --tenant acme
```

The [commands page](../guides/commands.md) goes on from here: it sends the signal the run
waits for, lets the payment fail and retries the run. `examples/commands/test_refunds.py`
drives the same commands in a test.
