"""The context: everything a node may do that touches the outside world.

Node code is re-executed when a run resumes after a crash, so it must be deterministic.
Anything that is not deterministic (a model call, a tool call, a lookup, the time, a
random number, a write) goes through the :class:`Context`, which records the result in
the journal and serves it from there on re-execution.

The context also tracks *taint*: the provenance of every piece of data that entered this
node visit. The accumulated taint is attached to any action the node proposes.
"""

from __future__ import annotations

import copy
import datetime
import enum
import re
import uuid
from abc import ABC, abstractmethod
from collections.abc import Awaitable, Callable, Collection, Iterator, Mapping, Sequence
from contextlib import contextmanager
from typing import TYPE_CHECKING, Any, Literal, ParamSpec, TypeVar

from pydantic import BaseModel

from .actions import ActionDescription, ActionResult
from .budget import BudgetUsage
from .connectors import Record
from .errors import ValidationFailedError
from .handoff import Handoff
from .llm import ModelRequest, ModelResponse
from .memory import ContextBundle, ContextQuery, MemoryWrite, MemoryWriteResult
from .provenance import Provenance, TrustLevel
from .refs import ContextRef
from .scope import Scope

if TYPE_CHECKING:
    from .step import StepFunction
    from .tools import Tool

__all__ = ["Context", "RunMode", "TaintCell"]

P = ParamSpec("P")
R = TypeVar("R")
T = TypeVar("T")

RunMode = Literal["live", "shadow", "eval", "replay"]

_MAX_RELEASED_STRING = 128
# Values of these types have a fixed shape. None of them can hold a sentence.
_SHAPED = (bool, int, float, enum.Enum, datetime.date, datetime.time, datetime.timedelta, uuid.UUID)


class TaintCell:
    """Accumulates the provenance of data seen by one node visit (or one quarantine block)."""

    __slots__ = ("_own", "parent")

    def __init__(self, initial: Provenance | None = None, parent: TaintCell | None = None) -> None:
        self._own = initial or Provenance.empty()
        self.parent = parent

    def add(self, provenance: Provenance | None) -> None:
        if provenance:
            self._own = self._own.union(provenance)

    @property
    def own(self) -> Provenance:
        return self._own

    @property
    def effective(self) -> Provenance:
        if self.parent is None:
            return self._own
        return self.parent.effective.union(self._own)


def _check_constrained(
    value: Any, *, allowed: Collection[str] | None, pattern: re.Pattern[str] | None, path: str = "value"
) -> None:
    """Raise unless ``value`` is a constrained value that cannot carry free-text instructions."""
    if value is None or isinstance(value, _SHAPED):
        return
    if isinstance(value, str):
        if allowed is not None and value in allowed:
            return
        if pattern is not None and len(value) <= _MAX_RELEASED_STRING and pattern.fullmatch(value):
            return
        raise ValidationFailedError(
            f"{path} is free text and cannot be released from quarantine; "
            "release an enum, a number, a boolean, or a string checked with allowed= or pattern="
        )
    if isinstance(value, list | tuple | set | frozenset):
        for index, item in enumerate(value):
            _check_constrained(item, allowed=allowed, pattern=pattern, path=f"{path}[{index}]")
        return
    if isinstance(value, BaseModel):
        # The names of declared fields come from the class. Anything else came with the data.
        for name in type(value).model_fields:
            _check_constrained(getattr(value, name), allowed=allowed, pattern=pattern, path=f"{path}.{name}")
        if value.model_extra:
            _check_constrained(value.model_extra, allowed=allowed, pattern=pattern, path=path)
        return
    if isinstance(value, Mapping):
        for key, item in value.items():
            # Whoever wrote the text may have chosen the key, so it is checked like a value.
            _check_constrained(key, allowed=allowed, pattern=pattern, path=f"a key of {path}")
            _check_constrained(item, allowed=allowed, pattern=pattern, path=f"{path}.{key}")
        return
    raise ValidationFailedError(f"{path} of type {type(value).__name__} cannot be released from quarantine")


class Context(ABC):
    """The API node code uses. The durable implementation lives in ``honeyguide-runtime``."""

    run_id: str
    workflow: str
    workflow_version: str
    node: str
    visit_id: str
    scope: Scope
    mode: RunMode
    handoff: Handoff | None
    """The typed handoff delivered to this node visit, if it was reached by a handoff."""

    _taint_cell: TaintCell

    # -- taint ------------------------------------------------------------------------

    @property
    def taint(self) -> Provenance:
        """Provenance of everything that has entered this node visit so far."""
        return self._taint_cell.effective

    def add_taint(self, provenance: Provenance | None) -> None:
        """Record that data with this provenance influenced the visit. Taint only ever grows."""
        self._taint_cell.add(provenance)

    def _taint_with_output(self, action: str, result: ActionResult) -> ActionResult:
        """A call's answer comes from outside, like a tool's result: label the visit with it."""
        if result.receipt is not None and result.receipt.output is not None:
            self.add_taint(Provenance.single(f"action:{action}", TrustLevel.EXTERNAL))
        return result

    @contextmanager
    def quarantine(self) -> Iterator[Context]:
        """Process untrusted content without tainting the rest of the node.

        Inside the block, use the yielded context for model calls and lookups. Their taint
        stays in the block. The only way to get data out is :meth:`release`, which accepts
        constrained values only (enums, numbers, booleans, validated strings), so free
        text written by an attacker cannot leave the block::

            with ctx.quarantine() as q:
                response = await q.model(classify_request)
                segment = q.release(response.parsed["segment"], allowed={"smb", "enterprise"})

        The released value still carries its sources, marked ``constrained``.

        The block keeps labels apart, not variables: a value that is carried out of the
        block without :meth:`release` loses its label. Take nothing else out.
        """
        child = copy.copy(self)
        child._taint_cell = TaintCell(parent=self._taint_cell)
        child._quarantine_parent = self  # type: ignore[attr-defined]
        yield child

    def release(self, value: T, *, allowed: Collection[str] | None = None, pattern: str | None = None) -> T:
        """Release a constrained value from a quarantine block into the enclosing context.

        Accepted are ``None``, numbers, booleans, enum members, dates, times, durations and
        UUIDs, a string that is in ``allowed``, and a string of at most 128 characters that
        matches ``pattern`` completely. Lists, tuples, sets, mappings and pydantic models
        are accepted when everything in them is. The keys of a mapping, and fields of a
        model that its class does not declare, are checked like values. Anything else
        raises :class:`~honeyguide.core.errors.ValidationFailedError`.
        """
        parent: Context | None = getattr(self, "_quarantine_parent", None)
        if parent is None:
            raise ValidationFailedError("release() can only be called on a context created by quarantine()")
        compiled = re.compile(pattern) if pattern is not None else None
        _check_constrained(value, allowed=allowed, pattern=compiled)
        parent.add_taint(self._taint_cell.own.constrained())
        return value

    # -- durable effects ---------------------------------------------------------------

    @abstractmethod
    async def step(self, fn: StepFunction[P, R], /, *args: P.args, **kwargs: P.kwargs) -> R:
        """Run a step, or return its journaled result if it already ran."""

    @abstractmethod
    async def model(self, request: ModelRequest) -> ModelResponse:
        """Call a model through the gateway. The response is journaled and never paid for twice."""

    @abstractmethod
    async def tool(self, tool: Tool, arguments: Mapping[str, Any]) -> Any:
        """Validate arguments, run a tool and label its result with the tool's trust level."""

    @abstractmethod
    async def propose(
        self,
        action: str,
        params: Mapping[str, Any] | BaseModel,
        *,
        rationale: str = "",
        evidence: Sequence[ContextRef] = (),
    ) -> ActionResult:
        """Propose a write. The action plane decides, executes, verifies and records it."""

    @abstractmethod
    def describe_action(self, action: str) -> ActionDescription:
        """Describe a registered action so it can be offered to a model as a tool."""

    @abstractmethod
    async def lookup(
        self, connector: str, object_type: str, record_id: str, *, fields: Sequence[str] | None = None
    ) -> Record:
        """Read one record live from a system of record (a just-in-time lookup)."""

    @abstractmethod
    async def query(
        self,
        connector: str,
        object_type: str,
        where: Mapping[str, Any],
        *,
        fields: Sequence[str] | None = None,
        limit: int = 50,
    ) -> list[Record]:
        """Find records live in a system of record."""

    @abstractmethod
    async def retrieve(self, query: ContextQuery | str, **options: Any) -> ContextBundle:
        """Assemble context from memory. Access filters apply before retrieval."""

    @abstractmethod
    async def remember(self, write: MemoryWrite) -> MemoryWriteResult:
        """Propose a memory write. It is validated, attributed and labelled with the current taint."""

    @abstractmethod
    async def sleep(self, seconds: float) -> None:
        """Sleep durably. Long sleeps release the worker and survive restarts."""

    @abstractmethod
    async def wait_signal(self, name: str, *, timeout: float | None = None) -> Any:
        """Wait for an external signal. Returns its payload, or ``None`` on timeout."""

    @abstractmethod
    async def now(self) -> float:
        """The current time, journaled so re-execution sees the same value."""

    @abstractmethod
    def random(self) -> float:
        """A deterministic pseudo-random number in ``[0, 1)``, stable across re-execution."""

    @abstractmethod
    def uuid(self) -> str:
        """A deterministic unique id, stable across re-execution."""

    @abstractmethod
    def elapsed(self) -> float:
        """Seconds since this node visit started, measured in a replay-safe way."""

    @abstractmethod
    async def pinned(self, key: str, loader: Callable[[], Awaitable[Any]]) -> Any:
        """Load a value once per run and keep it for the run's lifetime.

        Used to pin prompt and configuration versions: the first call stores the loaded
        value on the run and every later call, from any node, gets the same value even if
        the underlying source has changed since.
        """

    @abstractmethod
    async def emit(self, name: str, payload: Mapping[str, Any] | None = None) -> None:
        """Add a custom event to the trace."""

    @property
    @abstractmethod
    def usage(self) -> BudgetUsage:
        """Tokens, cost and call counts consumed by this node visit so far."""
