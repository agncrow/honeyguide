# MCP examples

Run the commands from the repository root after
[installing Honeyguide](../getting-started/installation.md#install) with the MCP SDK
(`pip install "honeyguide[mcp]"`). Neither needs a database server or an API key.

Both scripts start the same small shop server, `examples/mcp/servers/shop.py`, as a process
of its own and talk to it over stdio. The [MCP guide](../guides/mcp.md) explains each
behaviour they show.

| Example | What it shows |
|---|---|
| [`governed_tools.py`](#an-agent-uses-an-mcp-servers-tools) | An agent uses the server's read tools, and its refund goes through the action plane and waits for a person. |
| [`governed_proxy.py`](#any-mcp-client-through-the-proxy) | Any MCP client uses the server through the governed proxy: reads pass, a refund waits for a person, and a call sent again is not a second refund. |

## An agent uses an MCP server's tools

```bash
uv run python examples/mcp/governed_tools.py
```

??? example "Source"

    ```python
    --8<-- "examples/mcp/governed_tools.py"
    ```

```text
--8<-- "examples/mcp/expected/governed_tools.txt"
```

## Any MCP client, through the proxy

```bash
uv run python examples/mcp/governed_proxy.py
```

??? example "Source"

    ```python
    --8<-- "examples/mcp/governed_proxy.py"
    ```

```text
--8<-- "examples/mcp/expected/governed_proxy.txt"
```
