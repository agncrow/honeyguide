"""The action registry: what may be written, by which action, under which rules.

An action is declared once, next to the connector it writes to. The declaration fixes the
object type, the fields the action may touch, its risk class and its business invariants.
A model can only ask for an action by name with parameters; it cannot widen what the
action does.

::

    actions = ActionRegistry()


    class AssignOwner(BaseModel):
        lead_id: str
        owner_id: str


    @actions.action(
        "lead.assign_owner", connector="crm", object_type="Lead", fields=["OwnerId"], risk="medium"
    )
    def assign_owner(p: AssignOwner) -> Write:
        '''Assign the lead to a sales rep.'''
        return Write.update(p.lead_id, {"OwnerId": p.owner_id})


    @assign_owner.invariant
    async def owner_is_active(check: Check[AssignOwner]) -> str | None:
        owner = await check.read("User", check.params.owner_id)
        if owner is None or not owner.get("IsActive"):
            return "the new owner must be an active user"
        return None
"""

from __future__ import annotations

import inspect
from collections.abc import Awaitable, Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Generic, Literal, TypeVar, get_type_hints

from pydantic import BaseModel

from honeyguide.core.actions import ActionDescription, ActionProposal, RiskClass
from honeyguide.core.connectors import Connector, Record
from honeyguide.core.errors import ConfigurationError, NotFoundError
from honeyguide.core.scope import Scope
from honeyguide.core.tools import _clean_schema

__all__ = ["MAX_WRITES", "ActionRegistry", "ActionSpec", "Check", "Invariant", "Write"]

P = TypeVar("P", bound=BaseModel)


MAX_WRITES = 50
"""The most records one action may write with :meth:`Write.several`."""


@dataclass(frozen=True)
class Write:
    """The write an action wants to make: which record, and which field values.

    For a call, ``changes`` holds the arguments and there is no record. ``object_type`` is
    ``None`` for a write to the action's own object type. A write made with
    :meth:`several` holds its writes in ``parts``.
    """

    operation: Literal["update", "create", "call", "delete", "several"]
    record_id: str | None
    changes: Mapping[str, Any]
    object_type: str | None = None
    parts: tuple[Write, ...] = ()

    @classmethod
    def update(cls, record_id: str, changes: Mapping[str, Any], *, object_type: str | None = None) -> Write:
        """Change fields of an existing record. ``object_type`` names another object type of
        the same system than the action's, for a write that is part of :meth:`several`."""
        return cls("update", record_id, dict(changes), object_type)

    @classmethod
    def create(
        cls, fields: Mapping[str, Any], *, record_id: str | None = None, object_type: str | None = None
    ) -> Write:
        """Create a record. Choose ``record_id`` yourself when the target allows it: a create
        with a known id can be checked after a lost response."""
        return cls("create", record_id, dict(fields), object_type)

    @classmethod
    def delete(cls, record_id: str, *, object_type: str | None = None) -> Write:
        """Delete a record. The target's connector must be a
        :class:`~honeyguide.core.connectors.DeleteConnector`. A delete cannot be compensated."""
        return cls("delete", record_id, {}, object_type)

    @classmethod
    def call(cls, arguments: Mapping[str, Any], *, operation: str | None = None) -> Write:
        """Run an operation that leaves no record to read back, such as a tool on an MCP
        server. The action's ``object_type`` names the operation, unless ``operation``
        names another one. The target's connector must be a
        :class:`~honeyguide.core.connectors.CallConnector`."""
        return cls("call", None, dict(arguments), operation)

    @classmethod
    def several(cls, *writes: Write) -> Write:
        """Write several records of the same system, one after the other, as one action.

        Policy decides on all of them together and a person approves all of them at once.
        The writes are made in the order given, each with its own idempotency key, and
        after a crash the action goes on from the first write that is not known to have
        been made. Most systems cannot change several records atomically, so a write that
        is refused leaves the earlier ones in place: the action ends saying which writes
        were made, and updates among them can be compensated. Put writes that cannot be
        undone, such as a delete, last.
        """
        return cls("several", None, {}, None, tuple(writes))


@dataclass
class Check(Generic[P]):
    """What an invariant can look at: the request, the current record, and reads on the target."""

    params: P
    write: Write
    record: Record | None
    """The record as it is now (``None`` for a create, and for an action that writes several records)."""
    scope: Scope
    proposal: ActionProposal
    connector: Connector
    object_type: str
    records: Sequence[Record | None] = ()
    """For an action that writes several records: each record as it is now, in the order of
    the writes (``None`` for a create or a call)."""

    async def read(
        self, object_type: str, record_id: str, *, fields: Sequence[str] | None = None
    ) -> Record | None:
        """Read another record from the same system, or ``None`` if it does not exist."""
        try:
            return await self.connector.read(self.scope, object_type, record_id, fields=fields)
        except NotFoundError:
            return None

    async def query(self, object_type: str, where: Mapping[str, Any], *, limit: int = 50) -> list[Record]:
        """Records of the same system whose fields equal the values in ``where``."""
        return await self.connector.query(self.scope, object_type, where, limit=limit)


Invariant = Callable[[Check[Any]], "Awaitable[str | None] | str | None"]
"""A business rule. Returns a message when the proposed write violates it, else ``None``."""

PlanFn = Callable[[Any], "Write | Awaitable[Write]"]
BatchKey = Callable[[ActionProposal], str]


@dataclass
class ActionSpec:
    """One registered action."""

    name: str
    connector: str
    object_type: str
    params_model: type[BaseModel]
    plan: PlanFn
    description: str = ""
    risk: RiskClass = RiskClass.LOW
    fields: frozenset[str] | None = None
    """Fields this action may write. ``None`` allows every writable field of the object."""
    reversible: bool = True
    invariants: list[Invariant] = field(default_factory=list)
    approvers: tuple[str, ...] = ()
    """Identities that may approve this action when policy asks for approval and names nobody."""
    approval_timeout: float | None = None
    on_timeout: Literal["expire", "escalate"] = "expire"
    escalate_to: tuple[str, ...] = ()
    batch_key: BatchKey | str | None = None
    """Groups small approvals so that a person can decide them together."""
    max_attempts: int | None = None

    def invariant(self, fn: Invariant) -> Invariant:
        """Decorator: add a business invariant to this action."""
        self.invariants.append(fn)
        return fn

    def describe(self) -> ActionDescription:
        return ActionDescription(
            name=self.name,
            description=self.description,
            parameters=_clean_schema(self.params_model.model_json_schema()),
            risk=self.risk,
        )

    def validate_params(self, params: Mapping[str, Any]) -> tuple[BaseModel | None, list[str]]:
        try:
            return self.params_model.model_validate(dict(params)), []
        except Exception as exc:
            errors = getattr(exc, "errors", None)
            if callable(errors):
                messages = [
                    f"{'.'.join(str(p) for p in item.get('loc', ())) or 'params'}: {item.get('msg', 'invalid')}"
                    for item in errors()
                ]
                return None, messages or [str(exc)]
            return None, [str(exc)]

    async def make_write(self, params: BaseModel) -> Write:
        result = self.plan(params)
        if inspect.isawaitable(result):
            result = await result
        if not isinstance(result, Write):
            raise ConfigurationError(
                f"action {self.name!r} must return Write.update(...), Write.create(...), "
                f"Write.delete(...), Write.call(...) or Write.several(...), not {type(result).__name__}"
            )
        return result

    def batch_key_for(self, proposal: ActionProposal) -> str | None:
        if self.batch_key is None:
            return None
        if callable(self.batch_key):
            return self.batch_key(proposal)
        return self.batch_key


class ActionRegistry:
    """All actions an application has declared."""

    def __init__(self) -> None:
        self._specs: dict[str, ActionSpec] = {}

    def action(
        self,
        name: str,
        *,
        connector: str,
        object_type: str,
        fields: Sequence[str] | None = None,
        risk: RiskClass | str | int = RiskClass.LOW,
        description: str | None = None,
        reversible: bool = True,
        approvers: Sequence[str] = (),
        approval_timeout: float | None = None,
        on_timeout: Literal["expire", "escalate"] = "expire",
        escalate_to: Sequence[str] = (),
        batch_key: BatchKey | str | None = None,
        max_attempts: int | None = None,
    ) -> Callable[[PlanFn], ActionSpec]:
        """Decorator: register a function that turns typed parameters into a :class:`Write`.

        The function takes one argument, a pydantic model, which becomes the action's
        parameter schema. Its docstring becomes the description shown to models.
        """

        def register(fn: PlanFn) -> ActionSpec:
            try:
                hints = get_type_hints(fn)
            except Exception as exc:
                raise ConfigurationError(f"cannot read the type hints of action {name!r}: {exc}") from exc
            parameters = list(inspect.signature(fn).parameters.values())
            if len(parameters) != 1:
                raise ConfigurationError(f"action {name!r} must take exactly one argument (its params model)")
            model = hints.get(parameters[0].name)
            if not (isinstance(model, type) and issubclass(model, BaseModel)):
                raise ConfigurationError(
                    f"the argument of action {name!r} must be annotated with a pydantic model"
                )
            spec = ActionSpec(
                name=name,
                connector=connector,
                object_type=object_type,
                params_model=model,
                plan=fn,
                description=(description or inspect.getdoc(fn) or "").strip(),
                risk=RiskClass.parse(risk),
                fields=frozenset(fields) if fields is not None else None,
                reversible=reversible,
                approvers=tuple(approvers),
                approval_timeout=approval_timeout,
                on_timeout=on_timeout,
                escalate_to=tuple(escalate_to),
                batch_key=batch_key,
                max_attempts=max_attempts,
            )
            self.add(spec)
            return spec

        return register

    def add(self, spec: ActionSpec) -> None:
        """Register an action. A name can be registered once."""
        if spec.name in self._specs:
            raise ConfigurationError(f"action {spec.name!r} is already registered")
        self._specs[spec.name] = spec

    def remove(self, name: str) -> ActionSpec | None:
        """Take an action out of the registry and return it, or ``None`` if there is none."""
        return self._specs.pop(name, None)

    def include(self, other: ActionRegistry) -> None:
        """Add every action of another registry, for example one a library ships."""
        for spec in other:
            self.add(spec)

    def find(self, name: str) -> ActionSpec | None:
        """The action called ``name``, or ``None``."""
        return self._specs.get(name)

    def get(self, name: str) -> ActionSpec:
        """The action called ``name``. Raises ``NotFoundError`` if there is none."""
        spec = self._specs.get(name)
        if spec is None:
            known = ", ".join(sorted(self._specs)) or "none"
            raise NotFoundError(f"no action named {name!r} is registered (registered: {known})")
        return spec

    def names(self) -> list[str]:
        """The names of all registered actions, sorted."""
        return sorted(self._specs)

    def __iter__(self) -> Iterator[ActionSpec]:
        return iter(self._specs.values())

    def __len__(self) -> int:
        return len(self._specs)

    def __contains__(self, name: object) -> bool:
        return name in self._specs
