# HTTP API example

Run the command from the repository root after
[installing Honeyguide](../getting-started/installation.md#install). It needs no database
server and no API key.

The script drives the HTTP API in the same process through httpx, so nothing listens on a
port. The [HTTP API guide](../guides/server.md) explains each behaviour it shows.

| Example | What it shows |
|---|---|
| [`runs_and_approvals.py`](#a-run-and-its-approval) | A service starts a run with its key, a person approves its change through the API, and a webhook receiver checks the signature of each notification. |

## A run and its approval

```bash
uv run python examples/server/runs_and_approvals.py
```

??? example "Source"

    ```python
    --8<-- "examples/server/runs_and_approvals.py"
    ```

```text
--8<-- "examples/server/expected/runs_and_approvals.txt"
```
