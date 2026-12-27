# Use with LangGraph and LangChain

Keep the agent you have, in LangGraph or LangChain, and put the tools that change things
behind Honeyguide. `SafeActions` wraps a LangChain tool and gives back a tool with the same
name, description and arguments. When the model calls it, the call becomes an
[action](write-back.md): policy decides whether a person has to approve it, the person
approves that exact call, the call is made once, and the ledger keeps who asked, who
approved and what the call answered. Tools that only read stay as they are.

It needs LangChain: `pip install "honeyguide[langchain]"`. `create_agent` comes from the
`langchain` package and interrupts from `langgraph`; install them too if your project does
not have them yet.

The examples on this page are files in `examples/langgraph`. Their output is recorded and
checked by the test suite. Their model is scripted, so they run offline; any LangChain chat
model can take its place.

## Put a tool behind Honeyguide

`safe.tool` takes a LangChain tool: a function decorated with `@tool`, a `StructuredTool` or
any `BaseTool`. Give the governed tool to the agent in place of the tool:

```python
--8<-- "examples/langgraph/refund_agent.py:agent"
```

`SafeActions()` keeps its ledger in `honeyguide.db` in the current folder, the file the
`honeyguide` commands use by default. Give it a Postgres URL in production. Each governed
tool is an action named `tools.<tool name>`, and its description tells the model that a
person may have to approve a call. Applications that share a database need a name each,
such as `SafeActions(url, name="billing")`, which makes it `billing.<tool name>`: a process
makes the approved calls of every action it knows by name.

Tools that [`langchain-mcp-adapters`](https://github.com/langchain-ai/langchain-mcp-adapters)
loads from an MCP server are LangChain tools, so they go in the same way.

What the model hears back depends on how the call ended:

| The call | What the model gets |
|---|---|
| was made | What the tool answered, as the tool's own message would carry it. |
| waits for a person | Without `interrupt=True`: `Not done yet: this call waits for a person's approval (...)`, which is not an error. With it, the graph pauses instead. |
| is being made, for somebody who asked before | `Not finished yet: this call is being made right now (...)`. |
| could not be made now | `Not done yet: this call could not be made now, and is tried again later (...)`. |
| may have been made, and Honeyguide is finding out | `Not known yet: this call may or may not have been made, and that is being found out (...)`. |
| was refused by policy, rejected, failed or expired | An error message, such as `Not done: the call was rejected: rejected by dana: refunded by phone (action act_...)`. The agent goes on and can tell the person. |
| may or may not have been made, and nobody can tell from here | An error message that starts with `Unknown outcome`, and a person finds out. |
| ran in shadow mode | `Recorded in shadow mode: nothing was done (...)`. |

## Pause the graph until a person decides

With `interrupt=True`, a call that waits for a person pauses the graph with LangGraph's
`interrupt()`. Like any interrupt, it needs a checkpointer. The interrupt carries the
request:

```python
--8<-- "examples/langgraph/refund_agent.py:pause"
```

`question` is a dict with `approval_id`, `action_id`, `action`, `tool`, `change` (the exact
call, as the person sees it), `reasons` (why policy asks a person) and `message`. The
person decides in Honeyguide, and then the graph is resumed with any value:

```python
--8<-- "examples/langgraph/refund_agent.py:approve"
```

The decision can come from anywhere that reaches the same database:

- `safe.approve(approval_id, by=...)` and `safe.reject(...)`, from your application;
- `honeyguide approvals list`, `approve` and `reject` on the command line, as the
  [CLI reference](commands.md#approvals) shows, with the same database (`--db`) and tenant;
- the approvals page, the API and the Slack buttons of the
  [HTTP service](server.md#decide-approvals), when it runs on the same database;
- any other process, through `ApprovalStore`.

A decision made through `safe.approve` makes the call at once. One made elsewhere is picked
up by the housekeeping of `SafeActions`, which runs every `sweep_interval` seconds (5 by
default). Resuming the graph before anyone decided pauses it again with the same request.
After a rejection, the tool answers the model with an error that says so.

When the model asks for several calls in one step, each one that waits has a question of
its own, and LangGraph wants an answer to each, by its id:

```python
state = agent.invoke(Command(resume={pause.id: True for pause in state["__interrupt__"]}), config)
```

The calls that are decided go on, and those that still wait pause the graph again.

This is the example's output:

```text
--8<-- "examples/langgraph/expected/refund_agent.txt"
```

## Without pausing the graph

Without `interrupt=True`, a call that waits answers the model at once that it waits, and
that it is made once it is approved. The agent can tell the person and finish its turn.
The housekeeping makes the call as soon as it is approved, whether or not anyone asks
again. When the model calls the tool again with the same arguments in the same thread, it
gets the answer of that call: the tool's answer once it was made.

`SafeActions(wait=...)` makes a call wait that many seconds for its outcome before it
answers, which suits approvals that come quickly.

## The same call is made once

Each call has an idempotency key that Honeyguide works out, and the same key is the same
action:

- **In a LangGraph thread**, the same tool with the same arguments is one action for as
  long as the thread lasts (`configurable.thread_id`). Asking again answers how that call
  ended, and a call that was made is not made again. An argument that the model leaves out
  counts with its default.
- **The same tool call**, which LangGraph runs again after an interrupt or a crash, gets
  its own action back, however that ended.
- **A call that a person rejected** stays rejected in the thread: asking again answers
  with the rejection, and nobody is asked twice.
- **A call that was not made for another reason**, because policy refused it, the tool
  refused it or the request expired, is a new request when the model asks again.
- **Outside a thread**, the same call with the same arguments is the same action while it
  waits, and for `repeat_window` seconds (600 by default) after it ended.

`key=` names the request yourself. It takes the arguments and returns a string, and calls
with the same string are one request, in every thread and for good. This allows one refund
per order, ever:

```python
governed = safe.tool(refund_order, key=lambda arguments: f"refund:{arguments['order_id']}")
```

A second call with another amount is not made. The model gets an error message that says
so and what became of the first one: `Not done: the same request was made before with other
arguments (amount_cents was 4250, not 5000), and it is made once. That call answered: ...`.
If the first one was not made, because it was refused, rejected or expired, the second is a
new request.

Such a name counts for everyone in the tenant: whoever asks with it learns what became of the
first request. When one user must not learn of another's, put the user into the name, or give
each customer a tenant with `scope_from`.

## When a tool raises an error

An error can mean that nothing was done, or that the call was made and only its answer got
lost. Honeyguide must not mix the two up, so what a tool raises says which it is:

| The tool | What it means |
|---|---|
| raises a `ToolException` of its own, or returns a `ToolMessage` with the status `error` | The call was not made. The model gets the tool's words as an error message, `Not done: the call was refused: ...`, and asking again is a new request. |
| raises anything else, or a `ToolException` over another error | The call may have been made. It is looked up or sent again if the tool takes a key, as [below](#after-a-crash), and otherwise the model hears `Unknown outcome` and a person finds out. |

A `ToolException` raised in an `except` block carries the error it was raised over, such as a
timeout, after which nobody knows. When your API says for certain that nothing was done,
raise it `from None`:

```python
@tool
def refund_order(order_id: str, amount_cents: int) -> dict:
    """Refund part of an order to the customer's card."""
    try:
        return payments.refund(order_id, amount_cents)
    except payments.CardExpired:  # the API refused: nothing was refunded
        raise ToolException("the card has expired") from None
```

A tool can also raise `PermanentError` from `honeyguide.core`, which says that nothing was
done, or `TransientError`, which says that nothing was done yet: the call is tried again a
little later, in up to four attempts. If the tool has `handle_tool_error` set, the model gets
the words that it makes of the error.

## After a crash

LangGraph resumes a thread from its last checkpoint, and runs the tool node again. A call
that was made answers as it did the first time. A call that was in flight when the process
died is the hard case: the tool may have done its work, and its answer is lost. Honeyguide
does not send it blindly a second time. Tell it how to find out:

- **`key_argument`**: the tool takes an idempotency key and passes it on to an API that
  makes a call with the same key once, as payment APIs do. Honeyguide fills it in with the
  action's id, hides it from the model, and sends the call again with the same key.
- **`lookup`**: a function that asks your system whether the call with this key was made.
  It takes the key and the arguments, and returns what the call answered, or `None` when
  it was not made, and then the call is made again. Give it only when `None` means that
  for certain.

`examples/langgraph/kill_and_resume.py` kills an agent's process with `kill -9` after the
payments API made a refund and before its answer came back, and resumes the thread in
another process from LangGraph's checkpoint. Its tool, behind Honeyguide:

```python
--8<-- "examples/langgraph/kill_and_resume.py:governed"
```

The same agent with the tool as most tools are written refunds twice; behind Honeyguide,
it refunds once:

```text
--8<-- "examples/langgraph/expected/kill_and_resume.txt"
```

Without either, a call whose outcome is unknown ends as `needs_human`: it is never sent
again on its own, and a person finds out, as the
[safe actions guide](write-back.md#when-a-person-has-to-look) explains. If they find that the
call was made, the model hears so when it asks again. If they find that it was not, asking
again is a new request.

A process that makes a call holds it for `claim_seconds` (30 by default, in
`PlaneSettings`) and renews that while the call takes, so what a crash left in flight is
free after at most that time. When the graph resumes sooner, the tool answers that the call
is being made right now, unless `wait` covers that time; the housekeeping settles it
meanwhile.

The housekeeping starts with the first call. Call `safe.start()` once the tools are wrapped,
when your application starts: calls that were approved while it was down are then made, and
calls that a crash cut off are settled, without waiting for someone to ask.

## Where a tool runs, and for how long

A tool runs where it would run without Honeyguide: a plain one in the thread that calls it,
an async one on the event loop that awaits it. Connections and clients that belong to a
thread or a loop go on working. A call that nobody waits for any more, because it was
approved later or elsewhere, is made in a thread of its own, or, for an async tool, on the
event loop that awaited it last, if that still runs.

A call may take as long as it takes. Give the clients that your tools use timeouts of their
own. `SafeActions(settings=PlaneSettings(write_timeout=...))` gives up on an async tool after
that many seconds, and the outcome of the call is then unknown. A plain function cannot be
stopped from outside, so the setting does not touch it.

In async code, use `await safe.aapprove(...)`, `areject`, `apending`, `atick` and `arun`
instead of the methods without the `a`, which hold up the event loop while they work.

`safe.close()`, or `await safe.aclose()`, gives calls that are being made 30 seconds to end, so
that what they did is recorded, and closes the database. A program that exits does it by
itself. `with SafeActions(...) as safe:` and `async with` close it too.

## Whom a call acts for, and what policy sees

| Setting | What it does |
|---|---|
| `scope` | Whom calls act for: tenant `default` and the principal `agent` by default. |
| `scope_from` | Picks the scope per call. It gets the call's `RunnableConfig`, so it can read `configurable`, and returns a `Scope`, or `None` to keep `scope`. |
| `trust` | How far the text that steered the agent can be trusted. `EXTERNAL` by default, because an agent may have read a customer's message or a web page, so the default policy asks a person before a medium-risk call too. Say `"user"` when only your own people talk to the agent. |
| `risk`, per tool | `high` by default, and the default policy asks a person before every high-risk call. With `medium`, it asks when `trust` is `EXTERNAL`. With `low`, it does not ask. `critical` is refused. |
| `policy` | Any [policy engine](write-back.md): rules in Python, OPA or Cedar. |
| `approvers`, `approval_timeout`, per tool | Who may approve when the policy names nobody, and how long a request may wait. |
| `mode` | `"shadow"` records what each call would do and makes none. |

## What a governed tool cannot take

A governed call may be made later, after an approval and in another process, so the tool
gets only the arguments the model gave, and only its answer counts. `safe.tool` refuses a
tool, with a `ConfigurationError` that says why, when it

- **needs an argument that LangChain or LangGraph fills in**: LangGraph state, the store, the
  tool runtime, the tool call's id or the run's `RunnableConfig`. The one exception is the
  argument named by `key_argument`. Let the tool look up what it needs from the arguments the
  model gives;
- **steers the graph**: it answers with a LangGraph `Command`, or calls `interrupt()` itself.
  `interrupt=True` pauses the graph for it;
- **has an argument named `config`**: LangChain keeps that name for itself and does not hand
  on what the model gives for it;
- **has the name of another tool.** A call is made by the tool that has its name, maybe later
  and in another process. Give one of the two another name with `name=`. The same goes for a
  tool that is built anew for each user or request and holds something of theirs, such as a
  client: build it once, and give it what differs as an argument.

What the model or your code gives a tool has to fit into the ledger as JSON. A call with an
object or a `SecretStr` in it is refused.

## Plain functions

`safe.tool` also wraps a plain function, sync or async, as a decorator. Calling it returns
an `ActionResult`, whose `status` says whether the call was made and whose `output` is what
the function returned:

```python
@safe.tool(risk="high")
def refund(order_id: str, amount_cents: int) -> dict:
    """Refund part of an order to the customer's card."""
    return payments.refund(order_id, amount_cents)


result = refund("A-100", 4250)
print(result.status)  # awaiting_approval
```

`refund.invoke(arguments, thread=...)` makes a call in a conversation, and
`honeyguide.actions.safe.describe(result)` turns a result into the sentence a model would
get. A function says with `PermanentError` that a call was not made, as
[above](#when-a-tool-raises-an-error); there is no `ToolException` for it. With `key=`, a call
with other arguments than the first one's comes back as `invalid`, and its `reasons` say what
became of the first.

A method goes in with its object, `safe.tool(payments.refund)`. A class, a generator, and a
function with arguments by position only, or with nothing but `*args` and `**kwargs`, are
refused: nobody could be told what a call gives them.

## Limits

- **How it is tested.** On every commit the tests run LangChain's `create_agent` on LangGraph
  with a chat model that follows a script. Every night the
  [live tests](../project/help.md#live-tests) run it with Claude Opus 5.5: a refund waits for
  a person, pauses the graph, is made once, and is not made after a rejection. By hand,
  governed tools were also run on LangGraph's development server (`langgraph dev`) and with
  tools that `langchain-mcp-adapters` loaded from an MCP server. They have not been run with
  another provider's model or on LangGraph's hosted platform yet.
- **Only calls through the governed tool count.** The tool or function itself, called
  directly, does its work without policy, approval or ledger.
- **An answer is kept as JSON.** So is a tool's artifact: an object without a JSON form is
  kept as its text.
- **What a call did cannot be read back.** Honeyguide knows what the tool answered, not what
  changed in the system behind it. The [safe actions guide](write-back.md) shows actions that
  preview a change field by field and read it back.
