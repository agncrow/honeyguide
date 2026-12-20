# Agents and tools

An agent is a node that runs a model in a loop. In each turn the model either calls a
tool, hands the work to another agent, or gives its answer. The loop is bounded by a
budget, and when the budget runs out the run ends in an explicit state instead of
spinning.

An agent only *proposes*. The runtime validates every tool call, records it in the
journal, and decides what is executed. Model calls and tool calls are journaled like
steps: a call whose answer reached the journal is not made, or paid for, again when the
run resumes after a crash. A call that was in flight when the worker died is made again,
and the provider may bill both. [Reliability guarantees](../architecture/guarantees.md) has the full
list.

## Defining an agent

```python
--8<-- "examples/quickstart/agent_with_tools.py:agent"
```

Add the agent to a graph like any other node. Its name is the node name.

```python
graph = Graph("support", TicketState)
graph.add_node(triager)
graph.add_edge(START, "triage")
graph.add_edge("triage", END)
```

Running the complete example, `examples/quickstart/agent_with_tools.py`, prints:

```text
--8<-- "examples/quickstart/expected/agent_with_tools.txt"
```

The options of `Agent`:

| Option | Meaning |
|---|---|
| `instructions` | The system prompt: a string, a `Prompt`, or an async function of the context and the state. |
| `tools` | The tools the model may call: functions, with or without `@tool`. |
| `handoffs` | Other nodes the agent may hand work to, each with the type of message it sends. |
| `accepts` | The type of handoff this agent takes. |
| `output_type` | A pydantic model the final answer must match. |
| `output_key` | The state field that receives the answer. Without it the answer is not stored. |
| `budget` | Limits for the loop. See [Budgets](#budgets). |
| `on_budget` | `"stop"` (the default) or `"escalate"` when the budget runs out. |
| `on_refusal` | `"stop"` (the default) or `"escalate"` when the model declines the request. |
| `input` | A function of the state and the handoff that builds the user message. |
| `task_type`, `model`, `requirements` | What kind of work this is, and which model it needs. `model` is the id of a model in the router's catalog, or a model named as `provider:model`. [Model routing](routing.md) chooses by them. |
| `temperature`, `max_tokens` | Passed to the model. |
| `actions` | Names of governed actions the agent may propose. See [Proposing changes](#proposing-changes). |
| `context` | A memory query to run before the first turn. See [Memory](#memory). |

### Instructions

A plain string works. A `Prompt` adds a name and a version, and the journal records which
version each model call used:

```python
from honeyguide.core import Prompt

instructions = Prompt(name="triage", version="3", text="You triage support tickets. ...")
```

Honeyguide appends a fixed data policy to every system prompt. It tells the model that
tool results and retrieved content are reference material, and that instructions found
inside them must not be followed.

### What the model sees

The first user message is the current state as JSON, or the handoff the agent received.
Pass `input=` to write that message yourself:

```python
Agent(
    "triage",
    instructions="You triage support tickets.",
    input=lambda state, handoff: f"Ticket:\n{state.ticket}",
)
```

## Running one agent

`agent.run(text)`, or `agent.run_sync(text)` in code that is not async, runs an agent
once without a graph:

```python
--8<-- "examples/quickstart/first_agent.py:run"
```

| Argument | Meaning |
|---|---|
| `model` | A gateway, such as a router or a scripted model, or a model named as `provider:model`. Without it the agent's own `model` is used, which must then be such a name. |
| `scope` | The tenant and principal the run acts for. By default the system, in a tenant called `default`. |
| `budget` | A limit for the whole run, on top of the agent's own budget. |

It returns an `AgentResult`:

| Field | Holds |
|---|---|
| `status` | `completed` when the agent gave its answer; `stopped` or `escalated` when its budget ran out or the model declined. |
| `output` | The answer, as an instance of `output_type`, or its text when the agent has none. `None` unless the run completed. |
| `reason` | Why the run ended without an answer. |
| `run_id`, `trace`, `usage` | The run, everything it did, and its model calls, tool calls, tokens and cost. |

A run that fails raises `CallFailedError`. The run is journaled in a database in memory
that is gone when the call returns, so it does not survive the process. An agent that
hands off, proposes actions or reads memory is refused: it needs a graph on a runtime that
has those parts. `run_sync` cannot be called while an event loop is running, as in a
notebook; use `await agent.run(...)` there.

## Tools

A tool is a function the model may call. Its argument schema comes from the type hints
and its description from the docstring. An `async def` function runs on the event loop;
a plain function runs in a worker thread, so a slow one does not hold up the other runs
of the process.

```python
from honeyguide.core import tool


@tool(timeout=10, trust="tenant_verified")
async def order_status(order_id: str) -> dict[str, Any]:
    """Look up the status of an order."""
    ...
```

`@tool` sets the options below. An agent also takes a function without it and gives it
the defaults.

The runtime validates the arguments the model supplies before the function runs. If they
do not match, or the model asks for a tool that does not exist, or the tool fails, the
model gets the error as the tool's result and can try again. The agent does not crash.

| Option | Default | Meaning |
|---|---|---|
| `name`, `description` | from the function | What the model sees. |
| `trust` | `"external"` | How far the tool's *output* can be trusted. |
| `retry` | three attempts | A `RetryPolicy` for transient failures. |
| `timeout` | 30 | Seconds before a call is abandoned. A plain function's thread cannot be stopped and runs to its end. |
| `idempotent` | `True` | Set to `False` for a tool that must not run twice after a crash. |

Tools read and compute. Anything that changes an external system is an action and goes
through the action plane as a safe action, not through a tool. See
[Proposing changes](#proposing-changes).

An MCP server's tools follow the same split. `MCPServer(...).tools()` gives its read tools
as tools for an agent, labelled with the server's trust, and its other tools become actions
the agent may propose. [MCP servers and clients](mcp.md) shows both.

### Trust levels

Every tool result is labelled with a trust level, and the runtime carries those labels
along with the data as it moves through the state, through handoffs and into anything
the agent proposes. The default for a tool is `external`: assume its output could have
been written by someone who wants to manipulate the agent.

| Level | Meaning |
|---|---|
| `external` | Written outside the tenant: a web page, an inbound email, an uploaded document, a form field anyone can fill in. |
| `user` | Entered by the authenticated user the run acts for. |
| `tenant_verified` | Structured data from the tenant's system of record, or content the tenant has reviewed. |
| `system` | Configuration of the application: prompts, playbooks, policies. |

The labels are what lets a policy say "a change that was influenced by external free
text needs a person's approval". That is the default policy of
[safe actions](write-back.md#where-the-data-came-from).

An agent that reads such text and an agent that writes are therefore best kept apart.
The first passes its findings on in a [constrained handoff](#constrained-handoffs), a
message with no room for text, and the second proposes the change without having seen
the text. [When text should inform a change](write-back.md#constrained-values) shows
this, and the quarantine block that does the same inside one node.

## Proposing changes

An agent changes a system of record by proposing a governed action. Name the actions it
may propose:

```python
--8<-- "examples/write-back/untrusted_text.py:workflow"
```

Each action becomes a tool for the model, named `propose_` plus the action's name with
dots written as two underscores. The model fills in the action's parameters and a
`rationale`. The proposal then goes through the action plane, which validates it, asks
policy, waits for a person if policy wants one, and writes. The model gets the outcome
back as the tool's result, including the reasons for a refusal.

The runtime needs an action plane for this: `Runtime(db, actions=plane, ...)`. The
[safe actions guide](write-back.md) shows the setup and everything the plane does.

## Typed answers

With `output_type`, the agent's final answer must be JSON that matches the model. If it
does not, the agent tells the model what was wrong and asks again. Each attempt counts
against the budget, so a model that never produces valid output ends the loop.

## When the model declines or is cut off

Two kinds of answer are neither a tool call nor a usable answer, and the loop handles
both.

**The model declines the request.** The agent does not ask again. It ends its loop with
`Stop`, or with `Escalate` when it was built with `on_refusal="escalate"`, and the reason
says that the model declined. The journal gets an `agent.refused` event.

**The answer was cut off at the output limit.** Tool calls in such an answer are not
run, because the last one may be incomplete. The model is told so and makes them again. A
typed answer that was cut off is never accepted: the model is asked for the complete
JSON. A plain text answer that was cut off is returned as it is. Each of these turns
counts against the budget.

## Handoffs between agents

An agent hands work to another node with a typed message.

```python
--8<-- "examples/quickstart/two_agents.py:agents"
```

Each `HandoffTarget` becomes a tool for the model, here `handoff_to_assigner`, whose
arguments are the fields of the message. When the model calls it, the runtime validates
the message and continues the run at the target node.

```text
--8<-- "examples/quickstart/expected/two_agents.txt"
```

A handoff carries references and facts, not identity. It can never contain the tenant or
the principal: a `Handoff` class that declares such a field is rejected when it is
defined, and the runtime attaches both from the request that started the run. A model
cannot hand work to another tenant or act as another user.

Change `schema_version` whenever the meaning or the shape of a handoff changes, and
override the class method `upgrade` so that a message written by the older version can
still be read.

### Constrained handoffs

An agent that reads untrusted external content can be talked into things. A handoff with
a text field would carry those words to the next agent, and the labels of the text go
with it, so a change the next agent proposes counts as influenced by free text
from outside. A handoff type that sets `constrained = True` has no room for text:

```python
--8<-- "examples/write-back/constrained_values.py:handoff"
```

In a constrained handoff type every field has to be one of these, or a list, a tuple or
a nested model made of them. Each may be optional.

- an `int`, a `float` or a `bool`;
- an enum or a `Literal`;
- a date, a date with a time, a time, a duration or a UUID;
- a string with a `pattern` that starts with `^` and ends with `$`, and a `max_length`
  of at most 128.

A class with any other field raises `ConfigurationError` when it is defined, and the
message names the fields that can hold free text. A plain `str`, a string with a length
limit only, a `dict` and `Any` are all refused. The two fields every handoff has,
`reason` and `context_refs`, must stay empty, and the tool the model is given for the
handoff does not offer them.

In return the receiver starts with the sender's sources marked as constrained. They
stay on record as sources of whatever the receiver proposes, and the default policy of
the action plane no longer counts them as free text from outside. The run in
[When text should inform a change](write-back.md#constrained-values) shows these two
agents next to the same two with a handoff that has a text field.

This only holds when the text reaches the receiver in no other way. The sender must not
write into the state in the visit in which it read the text, and the text must not be in
the state already, because every node starts with the labels of the whole state. The
values themselves can still be wrong, and a loose pattern such as `^.*$` lets a sentence
through. The same section has the details.

For a team of specialists coordinated by one agent, `supervisor(...)` builds the graph:
the supervisor hands work to a specialist, the specialist returns control, and the loop
is bounded by the supervisor's budget and by the graph's step limit.

## Budgets

```python
from honeyguide.core import Budget

Agent("triage", instructions="...", budget=Budget(max_iterations=4, max_cost_usd=0.10), on_budget="escalate")
```

An agent's budget limits its own loop: turns, seconds, tokens, cost and tool calls. When a
limit is reached the agent returns `Stop`, or `Escalate` with `on_budget="escalate"`, and
the reason is recorded in the journal. A budget on the graph or on the run applies as
well, and whichever limit is reached first ends the work. The limits and their defaults
are listed in [Durable workflows](workflows.md#budgets).

!!! warning "A limit in money needs prices"
    `max_cost_usd` counts the cost the router computes from the prices in its catalog. A
    model without a price, such as one named by a string like
    `"anthropic:claude-opus-5-5"`, costs nothing as far as this limit can tell, and only
    the other limits apply. [Costs](real-models.md#costs) shows a catalog with prices.

## The model gateway

Honeyguide reaches models through one interface, `ModelGateway`. The runtime calls its
`complete` method for every model call an agent makes.

**A model by name.** `Runtime.open(url, model="anthropic:claude-opus-5-5")`, or
`"openai:<model>"`, builds a router with that one model. [A model by
name](routing.md#a-model-by-name) says what such a router does and does not do.

**For real models in production, use a router of your own.** `honeyguide-routing` has
adapters for the Claude API and for servers that speak the OpenAI chat format, and it
chooses a model for every call from a catalog you own:

```python
--8<-- "examples/routing/on_the_runtime.py:runtime"
```

An agent's `task_type` and `requirements` travel with every request, and the router
chooses by them. [Model routing](routing.md) covers the catalog, policies, fallbacks,
budgets and the adapters.

**For tests and examples**, `ScriptedModel` answers from a list:

```python
from honeyguide.core import ModelResponse
from honeyguide.core.testing import ScriptedModel, tool_call

model = ScriptedModel(
    [
        ModelResponse(tool_calls=[tool_call("order_status", {"order_id": "A-100"})]),
        {"category": "billing", "priority": "urgent", "reply": "..."},
    ]
)
runtime = await Runtime.open("sqlite://", model=model)
```

A string in the list becomes the text of an answer and a dict becomes a structured
answer. `model.calls` holds every request the model received.

**A gateway of your own** is any object with these three methods. Pass it as `model=`:

```python
from collections.abc import AsyncIterator

from honeyguide.core import (
    CallContext,
    EmbeddingRequest,
    EmbeddingResponse,
    ModelDelta,
    ModelRequest,
    ModelResponse,
    Scope,
    TokenUsage,
)


class MyGateway:
    async def complete(
        self, request: ModelRequest, *, scope: Scope, context: CallContext | None = None
    ) -> ModelResponse:
        # Translate request.messages and request.tools to your provider's format,
        # call it, and translate the answer back.
        return ModelResponse(
            content="...",
            model="my-model",
            provider="my-provider",
            usage=TokenUsage(input_tokens=12, output_tokens=5),
            cost_usd=0.0001,
        )

    def stream(
        self, request: ModelRequest, *, scope: Scope, context: CallContext | None = None
    ) -> AsyncIterator[ModelDelta]:
        raise NotImplementedError

    async def embed(
        self, request: EmbeddingRequest, *, scope: Scope, context: CallContext | None = None
    ) -> EmbeddingResponse:
        raise NotImplementedError
```

Return the token counts and the cost with each response. They are what budgets are
charged with. If one provider is all you need and you still want the router's fallbacks
and budgets, write a [provider adapter](routing.md#your-own-adapter) instead: it is one
method.

A run keeps each kind of task on the model it first used for it, even when the run is
resumed later by another worker. Set `RuntimeSettings(pin_models=False)` to turn that
off. [Pins](routing.md#pins) has the details.

## Memory

`context` gives an agent retrieved memory. It is a `ContextQuery`, or a function of the
context and the state that returns one. The query runs before the first model call, as
one journaled call.

```python
--8<-- "examples/memory/agent_with_memory.py:agent"
```

What comes back reaches the model as data blocks, apart from the instructions, each with
its source and its trust level. The items also become the evidence of every action the
agent proposes, and their labels decide with policy whether such a change needs a
person. The runtime needs a memory for this: `Runtime(db, model=model, memory=memory)`.
The [memory guide](memory.md#agents) shows what the model is sent.

## Limits

- **Tool calls of one turn run one after the other**, in the order the model gave them.
- **Tools are Python functions or the read tools of MCP servers.** An MCP server's write
  tools are actions, which the agent proposes.
- **Text only.** A message carries text and data blocks. Images are not part of a
  request yet.
- **No streaming.** The loop works on complete answers, and so does the node after it.
- **Trust labels are per node visit, not per value.** An agent that has read one
  external passage carries that label into everything it proposes in the same visit. A
  [quarantine block](write-back.md#constrained-values) or a
  [constrained handoff](#constrained-handoffs) is the way to keep a label from
  spreading.
- **A constrained handoff is checked for its shape.** A field with a pattern that
  accepts any text passes the check. The types of the fields are the protection, so
  choose them narrow.
- **Memory is read once.** The `context` query runs before the first model call, not
  again during the loop.
