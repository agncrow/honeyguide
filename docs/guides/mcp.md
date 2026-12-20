# MCP servers and clients

The [Model Context Protocol](https://modelcontextprotocol.io) (MCP) is how agents and
applications share tools. A server offers tools; a client, such as Claude Desktop, Claude
Code, Cursor or an agent, calls them. Some tools only read, such as looking up an order.
Others change something, such as refunding it, and MCP itself has no say over when such a
tool may run, whether a person has to agree first, or what happens when a client sends the
same call twice.

Honeyguide works with MCP in two directions, and in both the writes go through the
[action plane](write-back.md):

- **An agent of yours uses an MCP server's tools.** The read tools become the agent's
  tools. The other tools become actions: the agent can ask for them, and the plane decides.
- **Any MCP client uses MCP servers through the governed proxy.** The client talks to the
  proxy instead of the servers. Reads pass through, and every write is decided by policy,
  approved by a person when the policy asks for it, and sent once. The proxy can also
  offer [your own workflows as tools](#your-workflows-as-tools).

Both need the MCP SDK, which `pip install "honeyguide[mcp]"` installs.

The examples on this page are files in `examples/mcp`. Their output is recorded and checked
by the test suite. They use a small shop server, `examples/mcp/servers/shop.py`, with four
tools: `find_order` and `list_refunds` are marked read-only, `refund_order` is marked as not
destructive, and `delete_customer` says nothing about itself.

## Reads and writes

`MCPServer` connects to one server and sorts its tools. The same settings apply when an
agent uses the server and when the proxy serves it.

```python
from honeyguide.actions.mcp import MCPServer

shop = MCPServer("shop", command=["python", "shop_server.py"])  # a subprocess, over stdio
crm = MCPServer("crm", url="https://mcp.example.com/mcp", headers={"Authorization": f"Bearer {token}"})
```

| Setting | What it decides |
|---|---|
| `command`, with `env` and `cwd` | Start the server as a subprocess and talk over its stdin and stdout. |
| `url`, with `headers` | Talk to a server over streamable HTTP. |
| `transport` | Anything `mcp.Client` accepts, such as a server in the same process for a test. |
| `reads`, `writes` | Which tools read and which write, by name. A tool counts as a read when you list it in `reads`, or when the server marks it read-only (`readOnlyHint`) and you did not list it in `writes`. Every other tool is a write. |
| `exclude` | Tools to hide. |
| `risk` | A write's risk class, by tool name. By default a write is `high`, or `medium` when the server marks it as not destructive (`destructiveHint: false`). With the default policy a high-risk write always waits for a person, and a medium-risk one does when text from outside may have steered it. |
| `trust` | How far what the read tools answer can be trusted. `EXTERNAL` by default: the server may pass on text that anyone wrote, such as the notes on an order. |
| `timeout` | Seconds a call may take. 30 by default. |

A server's annotations are its own claims, and a tool without them counts as a write. If a
server marks a tool read-only that changes something, list it in `writes`.

When the connection drops, it is opened again in the background, waiting 0.5 seconds at
first and up to 30 seconds between attempts. A read is retried meanwhile, and a write
waits. A write that was in flight when the connection dropped is not sent again: the server
may have run it, and MCP has no way to ask, so the action ends as `needs_human` and a person
finds out.

## An agent uses an MCP server's tools

`shop.tools()` gives the read tools, as tools for an agent. Every call is journaled, and its
answer enters the run labelled with the server's trust. `shop.action_names(...)` names the
write tools the agent may ask for, as actions called `<server>.<tool>`:

```python
--8<-- "examples/mcp/governed_tools.py:connect"
```

The server is also the connector that runs those actions, so the plane gets the server's
actions and the server itself:

```python
--8<-- "examples/mcp/governed_tools.py:plane"
```

The agent looks the order up and asks for a refund. The order came from a server whose
answers count as outside text, so the default policy asks a person before the refund, which
is a medium-risk write. Once the person approves the exact call, the refund runs once, and
the server's answer goes back to the agent and into the ledger:

```text
--8<-- "examples/mcp/expected/governed_tools.txt"
```

An MCP write is a *call*: there is no record to read before the write or after it, so the
plane cannot preview a field-level change or verify one. What a person approves is the tool
and its exact arguments, and what the ledger keeps is that call and the server's answer
(`receipt.output`).

## Any MCP client, through the governed proxy

`MCPProxy` serves the tools of one or more MCP servers to any MCP client. The client sees
each tool as `<server>__<tool>`, with the server's own description and schema; a write
tool's description adds that Honeyguide governs it. The proxy adds a tool of its own,
`honeyguide_action_status`, which tells the client how a call that had to wait ended.

```python
--8<-- "examples/mcp/governed_proxy.py:proxy"
```

In the example, the MCP SDK's client stands in for Claude Desktop or Cursor and talks to the
proxy in the same process:

```python
--8<-- "examples/mcp/governed_proxy.py:run"
```

The client looks the order up, which passes through, and asks for a refund. As with the
agent, the order came from outside, so the refund waits for a person. When the client sends
the same call again, as clients do after a timeout, it gets the first refund back instead of
a second one. The tool that says nothing about itself is high risk, so it waits for a person
whatever steered it:

```text
--8<-- "examples/mcp/expected/governed_proxy.txt"
```

### Use it from Claude Desktop or Claude Code

Put the proxy in a module of your project, such as `governed.py`:

```python
from honeyguide.actions.mcp import MCPServer
from honeyguide.server.mcp_proxy import MCPProxy

proxy = MCPProxy([MCPServer("shop", command=["python", "/path/to/project/shop_server.py"])])
```

A desktop client starts the proxy itself, as a command, and talks to it over stdio. It does
not start the command in your project's folder, so name everything with a full path: the
`honeyguide` command in your project's virtual environment, the database, and the folder
your module is in, as `PYTHONPATH`. In Claude Desktop's `claude_desktop_config.json`:

```json
{
  "mcpServers": {
    "honeyguide": {
      "command": "/path/to/project/.venv/bin/honeyguide",
      "args": ["mcp-proxy", "--proxy", "governed:proxy", "--db", "sqlite:////path/to/project/governed.db"],
      "env": {"PYTHONPATH": "/path/to/project"}
    }
  }
}
```

In Claude Code, the same command goes after `--`:

```console
$ claude mcp add --env PYTHONPATH=/path/to/project --transport stdio honeyguide \
    -- /path/to/project/.venv/bin/honeyguide mcp-proxy --proxy governed:proxy \
    --db sqlite:////path/to/project/governed.db
```

Over stdio the proxy writes nothing to stdout but the protocol; what it has to say goes to
stderr, which Claude Desktop keeps in its MCP logs. Calls act for the proxy's `user`, the
login name by default, in its `tenant`.

For a proxy that several people or agents share, serve it over streamable HTTP. Every
request then needs a key, as for the [HTTP API](server.md#keys-and-who-a-request-acts-for):
one of the proxy's `api_keys`, or the key in `HONEYGUIDE_API_KEY`. A call acts for the key's
tenant and principal.

```console
$ export HONEYGUIDE_API_KEY=...
$ honeyguide mcp-proxy --proxy governed:proxy --db postgresql://... --http --port 8100
$ claude mcp add --transport http honeyguide http://127.0.0.1:8100/mcp \
    --header "Authorization: Bearer $HONEYGUIDE_API_KEY"
```

The [command line reference](commands.md#mcp-proxy) has the options of
`honeyguide mcp-proxy`.

### When a call waits for a person

A call that needs approval is held for `wait` seconds, 30 by default. If a person approves
it meanwhile, the call answers with the tool's result. Otherwise it answers that it waits,
with the action's id, and is sent once it is approved; `honeyguide_action_status` with that
id tells the client later how it ended. A rejected, denied or invalid call answers as an
error that says why, and the tool was not called.

People decide with `honeyguide approvals` on the proxy's database, or on the approvals page
and the API of [`honeyguide serve`](server.md#decide-approvals) on the same database. An
application can share its database with the proxy: each action plane continues only the
actions it declares, and leaves the others to their own plane.

### Calls that come again

A client that gets no answer tries again. The proxy treats a call with the same arguments
from the same caller within `repeat_window` seconds, 10 minutes by default, as the same
action: the client gets the first call's answer, or its status, and the tool is not called a
second time. After the window, or when the first call did not run because it was rejected,
denied or invalid, the same call is a new action. A client that knows better can name the
action itself, with the key `honeyguide/idempotency-key` in the call's `_meta`.

### What a call may have been steered by

The proxy cannot see the conversation behind a call. It knows what the same caller read
through it, so for `remember_reads` seconds, an hour by default, what a read tool answered
counts as having steered the caller's later calls, with its server's trust. After a read
from a server that outsiders write to, the default policy asks a person before a
medium-risk call.

What the client itself sends counts as the caller's own words. A client that also has tools
the proxy does not see, such as a browser or a mailbox, may be passing on outside text in
its arguments: give it `untrusted_client=True`, and every call counts as steered by such
text.

| `MCPProxy` option | Meaning |
|---|---|
| `servers` | The `MCPServer` objects whose tools it serves. |
| `policy`, `settings` | The action plane's policy and settings. The default policy is the one the [safe actions guide](write-back.md) describes. |
| `tenant`, `user`, `roles` | Whom calls over stdio act for. The tenant is `default` and the user the login name, when not given. |
| `api_keys` | The keys requests over HTTP must carry. |
| `wait` | Seconds a call that needs approval waits for the decision. 30 by default. |
| `repeat_window` | Seconds within which the same call from the same caller is the same action. 600 by default. |
| `remember_reads` | Seconds for which a read steers the same caller's later calls. 3600 by default. |
| `untrusted_client` | Every call counts as steered by outside text. |
| `prefix` | List tools as `<server>__<tool>`. With `prefix=False` the servers' own names are used, and they must be unique. |
| `tick_interval` | Seconds between two rounds of the plane's housekeeping: timeouts of approvals, writes decided while nobody waited. 5 by default. |

In your own code, `proxy.running(db)` opens the servers and the plane, and
`proxy.http_app()` gives the streamable HTTP service as an ASGI application.

## Your workflows as tools

The proxy can offer workflows of your application to MCP clients as tools, beside the
tools of MCP servers or on their own. A call starts a durable run for the caller, with the
call's arguments as the run's input, and answers with the run's result.

```python
--8<-- "examples/mcp/workflow_tools.py:proxy"
```

`app` is a function that takes the database and returns your runtime, as for
[`--app`](commands.md#setup), or an object with a `runtime` attribute. `workflows` picks
the workflows by name, or as a `WorkflowTool`; without it, every registered workflow is a
tool. The runtime must use the database the proxy is given, because the proxy keeps
the runs there.

| `WorkflowTool` option | Meaning |
|---|---|
| `workflow` | The workflow's name, as it is registered. |
| `name` | The tool's name. The workflow's name by default. |
| `description` | What the tool does, for the client's model. The graph's description by default. |
| `fields` | The state fields a client may give. Every field by default: name the inputs, so that a client's model does not fill in fields that the workflow sets itself. A field the state requires must be among them. |
| `version` | The workflow's version. The default version when not given. |

What a call does:

- **It answers with the result** when the run ends within `wait` seconds. A run that
  waits longer, for a person or a signal, answers with its run id, and the proxy's
  `honeyguide_run_status` tool tells the client later how the run ended. A run that
  failed, stopped, escalated or was cancelled answers as an error that says why.
- **The same call is the same run.** A call with the same arguments from the same caller
  within `repeat_window` seconds gets the first call's run, unless that run failed,
  stopped or was cancelled; then the call starts a new one.
- **It acts for the caller.** The run's scope is the proxy's `user` over stdio, or the
  key's tenant and principal over HTTP, and the run's tag `mcp_proxy` holds the proxy's
  name.
- **The proxy executes the runs** in its own process. With `worker=False` it only starts
  them, and [workers](commands.md#worker) of your own on the same database execute them.

```bash
uv run python examples/mcp/workflow_tools.py
```

```text
--8<-- "examples/mcp/expected/workflow_tools.txt"
```

`honeyguide mcp-proxy --proxy module:proxy` serves such a proxy as it serves any other.

## Limits

- **Annotations are claims.** A server decides what its tools say about themselves. List a
  tool in `writes` or set its `risk` when you know better.
- **Unknown outcomes go to a person.** MCP has no way to ask a server whether a call took
  effect, so a write that was cut off ends as `needs_human`, and is not sent again.
- **Only tools.** The proxy serves the servers' tools. Resources, prompts and requests from
  a server for more input are not passed on.
- **Steering is tracked per caller.** MCP requests carry no conversation, so the proxy
  remembers reads per caller. Two conversations of one person count as one, which errs on
  the side of asking.
- **A failed write's error text** goes back to the model without the outside-text label.
- **Tested with the MCP SDK's client**, in the same process, over streamable HTTP and over
  stdio. It has not been tried with Claude Desktop, Claude Code or Cursor themselves yet.
