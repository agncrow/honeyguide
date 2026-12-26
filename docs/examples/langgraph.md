# LangGraph examples

Run the command from the repository root after
[installing Honeyguide](../getting-started/installation.md#install). The example needs
LangChain and LangGraph, which a clone installs with `uv sync`, and no API key: its model
is scripted. [Use with LangGraph and LangChain](../guides/langgraph.md) explains what it
shows.

| Example | What it shows |
|---|---|
| [`refund_agent.py`](#a-refund-that-waits-for-a-person) | A LangGraph agent made with `create_agent` looks an order up and asks for a refund. The graph pauses until a person approves the exact call, the refund is made once, and when the model asks for it again it gets the same refund back. |

## A refund that waits for a person

```bash
uv run python examples/langgraph/refund_agent.py
```

??? example "Source"

    ```python
    --8<-- "examples/langgraph/refund_agent.py"
    ```

```text
--8<-- "examples/langgraph/expected/refund_agent.txt"
```
