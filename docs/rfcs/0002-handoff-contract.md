# RFC 0002: The handoff contract

| | |
|---|---|
| Status | Accepted |
| Schema version | One per handoff type, declared on the class |
| Code | `honeyguide.core.handoff`, `honeyguide.core.refs` |
| Guide | [Agents and tools](../guides/agents.md), [Durable workflows](../guides/workflows.md#handoffs) |

## Summary

When one node hands work to another, it sends a typed message, a *handoff*. This RFC
fixes what a handoff may contain, the envelope it travels in, when it is validated, and
how a handoff type changes over time.

## Why this needs a contract

A handoff is the interface between two agents that are often written by different
people and deployed at different times. It is also stored: a run that parks between two
nodes keeps the handoff in its checkpoint, possibly for days, and the node that finally
reads it may be newer code than the node that wrote it. An untyped dictionary passed
between agents is where a multi-agent system quietly loses fields, and where an
instruction from one agent's context slips into the next agent's authority.

## The payload

A handoff type is a pydantic model that subclasses `Handoff`:

```python
from typing import ClassVar, Literal

from honeyguide.core import Handoff


class QualifiedLead(Handoff):
    schema_version: ClassVar[str] = "1"
    lead_id: str
    segment: Literal["smb", "mid_market", "enterprise"]
```

Every handoff has two fields from the base class: `context_refs`, references to the
context the receiver should load, and `reason`, a sentence for people and traces.

Rules:

1. A handoff type forbids unknown fields. A payload with a field the type does not
   declare is invalid.
2. A handoff never carries the tenant or the principal. A type that declares one of
   `tenant`, `tenant_id`, `principal`, `principal_id`, `scope`, `acting_as`,
   `on_behalf_of` or `impersonate` is rejected when the class is defined. The runtime
   gives every node the scope of the authenticated request that started the run, and
   nothing an agent says can change it.
3. A handoff carries references to large or sensitive context, not copies. A reference
   has `kind`, `ref` and `note`. The receiver reads the context again under its own
   access checks.

## The envelope

The runtime wraps the payload in an envelope. The envelope is what the journal and the
checkpoint store, and what the receiving node is given.

```json
--8<-- "docs/rfcs/examples/handoff-envelope.json"
```

| Field | Meaning |
|---|---|
| `schema_name` | The module and class name of the handoff type. |
| `schema_version` | The `schema_version` of the type when the payload was written. |
| `source`, `target` | The node that sent the handoff and the node it is for. |
| `payload` | The handoff as JSON. |
| `provenance` | The labels of the data the sender had seen. The receiver starts with them. |

## Sending and receiving

A node sends a handoff with `Command(goto=..., handoff=...)` or with `Send(node,
handoff)`. An agent sends one by calling the handoff tool the runtime gives it for each
of its `handoffs` targets. The tool's arguments are validated against the handoff type
before anything is sent.

A node receives handoffs only if it declares the type it takes, with `accepts=`. Inside
the node the handoff is `ctx.handoff`.

Rules:

1. An envelope is validated twice: when it is sent, against the type the target node
   accepts, and again when the target node starts. A handoff of the wrong type, or one
   that does not validate, fails the sender. It never reaches the receiver.
2. A node that declares no `accepts` type cannot be sent a handoff.
3. The receiver's provenance starts as the union of the state's labels and the labels in
   the envelope. Data keeps its labels when it moves from one agent to the next.
4. The envelope is recorded in the journal on the sender's `node.completed` event and on
   the receiver's `node.started` event, and in the checkpoint while the receiver is due.

## Versions

Change `schema_version` on the class whenever the shape or the meaning of the payload
changes. A receiver that gets an envelope written with another version calls the type's
`upgrade(payload, from_version)`, which returns a payload for the current version:

```python
class QualifiedLead(Handoff):
    schema_version: ClassVar[str] = "2"
    lead_id: str
    segment: Literal["smb", "mid_market", "enterprise"]
    score: int

    @classmethod
    def upgrade(cls, payload: dict, from_version: str) -> dict:
        if from_version == "1":
            return {**payload, "score": 0}
        return super().upgrade(payload, from_version)
```

Rules:

1. Without an `upgrade` that accepts the old version, an envelope with another version
   is refused. It is never read as if it were current.
2. `schema_name` is the module and class name. Moving or renaming a handoff class changes
   it, and envelopes stored under the old name no longer open. Do not move or rename a
   handoff class while runs that hold it are parked.

## Constrained handoffs

A handoff type may declare `constrained: ClassVar[bool] = True`. Such a type promises
that no value in its payload can hold free text, and the runtime relies on that promise
when it labels the receiver's data.

```python
class QualifiedLead(Handoff):
    constrained: ClassVar[bool] = True
    lead_id: str = Field(pattern=r"^[A-Za-z0-9-]+$", max_length=40)
    segment: Literal["smb", "mid_market", "enterprise"]
    score: int = Field(ge=0, le=100)
```

Rules:

1. Every field of a constrained type is a constrained value: an integer, a number, a
   boolean, null, an enum or constant, a string whose JSON Schema has one of the
   formats `date`, `date-time`, `time`, `duration` or `uuid`, or a string with a
   `pattern` that starts with `^` and ends with `$` and a `maxLength` of at most 128
   (`MAX_CONSTRAINED_STRING`). Arrays and objects are constrained when all their items
   and declared properties are. An object that allows properties it does not declare is
   not, because its keys are text.
2. The check runs on the JSON Schema of the type when the class is defined, and again
   when the first handoff of the type is put into an envelope. A type that fails it
   raises `ConfigurationError`, and the message names every path that can hold free
   text.
3. In a constrained handoff `reason` is empty and `context_refs` is empty. A payload
   that sets either is invalid. The handoff tool an agent is given for a constrained
   type does not have the two parameters.
4. When a constrained handoff is put into an envelope, every label of the sender's
   provenance is marked `constrained`. No source is dropped: the receiver's proposals
   still name them. `Provenance.has_untrusted_text()` does not count a label that is
   marked.
5. The check is about the shape of the type. It does not judge how strict a pattern is,
   and it does not make a value correct. A constrained value chosen under the influence
   of hostile text is still a value the type allows.

The promise covers the envelope only. A sender that also writes into the state in the
same visit puts its unmarked labels on the fields it writes, and the receiver starts
with those too (rule 3 of [Sending and receiving](#sending-and-receiving)).

## Not covered

Handoffs between runs, and handoffs to agents outside Honeyguide, are outside this RFC.
