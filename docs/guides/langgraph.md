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

!!! note "New on main"

    `SafeActions` and the LangChain drop-in are on the `main` branch and come with the next
    release. Until then, run them from a clone of the repository.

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
person may have to approve a call.

What the model hears back depends on how the call ended:

| The call | What the model gets |
|---|---|
| was made | What the tool answered, as the tool's own message would carry it. |
| waits for a person | Without `interrupt=True`: `Not done yet: this call waits for a person's approval (...)`, which is not an error. With it, the graph pauses instead. |
| could not be made now | `Not done yet: this call could not be made now, and is tried again later (...)`. |
| was refused by policy, rejected, failed or expired | An error message, such as `Not done: the call was rejected: rejected by dana: refunded by phone (action act_...)`. The agent goes on and can tell the person. |
| may or may not have been made | An error message that starts with `Unknown outcome`, and a person finds out. |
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
- any other process, through `ApprovalStore`.

A decision made through `safe.approve` makes the call at once. One made elsewhere is picked
up by the housekeeping of `SafeActions`, which runs every `sweep_interval` seconds (5 by
default). Resuming the graph before anyone decided pauses it again with the same request.
After a rejection, the tool answers the model with an error that says so. This is the
example's output:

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
  ended, and a call that was made is not made again.
- **The same tool call**, which LangGraph runs again after an interrupt or a crash, gets
  its own action back, however that ended.
- **A call that a person rejected** stays rejected in the thread: asking again answers
  with the rejection, and nobody is asked twice.
- **A call that was not made for another reason**, because policy refused it, the tool
  failed or the request expired, is a new request when the model asks again.
- **Outside a thread**, the same call with the same arguments within `repeat_window`
  seconds (600 by default) is the same action.

`key=` names the request yourself. It takes the arguments and returns a string, and calls
with the same string are one action, whatever else differs. This allows one refund per
order, ever:

```python
governed = safe.tool(refund_order, key=lambda arguments: f"refund:{arguments['order_id']}")
```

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
again on its own, and a person finds out, as the [safe actions guide](write-back.md)
explains. A call left in flight is held by the process that made it for `claim_seconds`
(30 by default, in `PlaneSettings`). When the graph resumes sooner, the tool answers that
the call is tried again later, unless `wait` covers that time; the housekeeping settles it
meanwhile.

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

A governed call may be made later, after an approval and in another process, so it gets
only the arguments the model gave. A tool that takes LangGraph state, the store, the tool
runtime or the tool call's id is refused when you wrap it. The one exception is the
argument named by `key_argument`.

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
get.
