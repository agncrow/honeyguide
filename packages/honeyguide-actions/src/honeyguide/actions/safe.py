"""Safe actions for code that does not run on Honeyguide: any function behind the action plane.

Wrap a function that changes something, such as a refund, and every call to it becomes an
action. Policy decides whether it may run, a person approves the exact call when the policy
asks for it, the function runs once for the same request, and the ledger records who asked,
who approved and what the function answered::

    from honeyguide.actions import SafeActions

    safe = SafeActions()  # the ledger is honeyguide.db; nothing else to set up


    @safe.tool(risk="high")
    def refund(order_id: str, amount_cents: int) -> dict:
        '''Refund part of an order to the customer's card.'''
        return payments.refund(order_id, amount_cents)


    result = refund(order_id="A-100", amount_cents=4250)  # waits for a person's approval

The tools of agent frameworks go in the same way, and come back as tools of the same
framework: ``safe.tool(langchain_tool)`` gives a LangChain tool for LangGraph and LangChain
agents (:mod:`honeyguide.actions.langchain`).

``SafeActions`` runs the action plane on an event loop of its own, in a background thread,
so one object serves plain code, async code and notebooks. Its housekeeping makes the calls
a person approved after their caller stopped waiting, sends again the calls that could not
be made, and finds out what became of a call that a crash left in flight.

What an error of the function says about the call:

* :class:`~honeyguide.core.errors.PermanentError`: nothing was done. The call fails.
* :class:`~honeyguide.core.errors.TransientError` and its
  :class:`~honeyguide.core.errors.RateLimitedError`: nothing was done yet. The call is tried
  again a little later.
* Any other error: the call may have been made before it was raised. It is looked up or
  sent again if the function takes a key (``key_argument``, ``lookup``), and otherwise a
  person finds out.
"""

from __future__ import annotations

import asyncio
import atexit
import concurrent.futures
import contextlib
import contextvars
import dataclasses
import datetime as dt
import decimal
import enum
import functools
import inspect
import json
import logging
import math
import os
import pathlib
import threading
import types
import uuid
import weakref
from collections.abc import Awaitable, Callable, Coroutine, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Literal, TypeVar, overload

from pydantic import BaseModel, RootModel

from honeyguide.core.actions import ActionDescription, ActionProposal, ActionResult, ActionStatus, RiskClass
from honeyguide.core.canonical import clean_text, content_hash, to_json, to_jsonable, with_bytes
from honeyguide.core.clock import Clock, SystemClock
from honeyguide.core.connectors import ConnectorCapabilities, ObjectSpec, Record, WriteReceipt
from honeyguide.core.db import Database, connect, default_database_url
from honeyguide.core.errors import (
    ConfigurationError,
    HoneyguideError,
    PermanentError,
    TransientError,
    UncertainOutcomeError,
    ValidationFailedError,
)
from honeyguide.core.ids import stable_id
from honeyguide.core.jsonschema import schema_errors
from honeyguide.core.provenance import Label, Provenance, TrustLevel
from honeyguide.core.scope import DEFAULT_TENANT, Principal, Scope
from honeyguide.core.tools import Tool

from .approvals import ApprovalRequest, ApprovalStatus
from .chain import LedgerChain
from .ledger import ActionRecord, ActionState, proposal_fingerprint
from .plane import _ROUND_SECONDS, IN_FLIGHT, REFUSED, UNSETTLED, ActionPlane, PlaneSettings
from .policy import PolicyEngine
from .registry import ActionRegistry, ActionSpec, Write
from .running import CALLER, Caller, Home, LoopThread, Runner

__all__ = ["SafeActions", "SafeFunction", "describe"]

log = logging.getLogger("honeyguide.actions.safe")

T = TypeVar("T")
F = TypeVar("F", bound=Callable[..., Any])

# A call whose action ended in one of these states was not made, so asking again is new.
_DID_NOT_RUN = frozenset(
    {
        ActionState.INVALID,
        ActionState.DENIED,
        ActionState.BLOCKED,
        ActionState.REJECTED,
        ActionState.EXPIRED,
        ActionState.CONFLICT,
        ActionState.FAILED,
        ActionState.CANCELLED,
    }
)
_OPEN_STATES = tuple(state for state in ActionState if not state.terminal)
_ENDED_STATES = tuple(state for state in ActionState if state.terminal)

_SIDE_BY_SIDE = 32
"""How many calls the housekeeping makes at the same time."""
_REPEATS = 200
"""How many times the same request is told apart within one ``repeat_window``."""
_MADE_BEFORE = "the same request was made before with other arguments"
"""How the reason begins of a call that is not made because its ``key`` names a request of before."""

_ALL: weakref.WeakSet[SafeActions] = weakref.WeakSet()
"""Every SafeActions of this process that is not closed."""


@atexit.register
def _close_all() -> None:  # pragma: no cover - runs when the interpreter exits
    for safe in list(_ALL):
        try:
            safe.close()
        except Exception:
            log.exception("closing %r failed", safe)


_LEFT_BEHIND: list[Any] = []
"""What a forked process inherited from its parent and must neither use nor close."""


def _after_fork() -> None:
    for safe in list(_ALL):
        safe._forked()


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_after_fork)


def describe(result: ActionResult) -> str:
    """What a model is told about a call: the function's answer, or where the call stands.

    The answer of a call that was made comes back as it is (JSON for anything but text).
    Every other outcome is one sentence that says what happened and names the action, so
    that a model can tell the person it works for, and ask again with the same arguments
    to learn how a waiting call ended.
    """
    status = result.status
    ids = f"action {result.action_id}"
    if status is ActionStatus.INVALID and result.reasons and result.reasons[0].startswith(_MADE_BEFORE):
        return "Not done: " + ". ".join([result.reasons[0], *map(_sentence, result.reasons[1:])])
    if status is ActionStatus.SUCCEEDED:
        if result.receipt is None:
            return f"Done: {'; '.join(result.reasons) or 'the call was made'} ({ids})."
        output = result.output
        return output if isinstance(output, str) else json.dumps(output, ensure_ascii=False)
    if status is ActionStatus.SHADOWED:
        return f"Recorded in shadow mode: nothing was done ({ids})."
    if status is ActionStatus.AWAITING_APPROVAL:
        approval = f"approval {result.approval_id}, " if result.approval_id else ""
        return (
            f"Not done yet: this call waits for a person's approval ({approval}{ids}). It is made once "
            "it is approved; ask again with the same arguments to see how it ended."
        )
    if status is ActionStatus.PENDING_RETRY:
        if IN_FLIGHT in result.reasons:
            return (
                f"Not finished yet: this call is being made right now ({ids}). "
                "Ask again with the same arguments to see how it ended."
            )
        if any(reason.startswith(UNSETTLED) for reason in result.reasons):
            return (
                f"Not known yet: this call may or may not have been made, and that is being found out ({ids}). "
                "Ask again with the same arguments to see how it ended."
            )
        return (
            f"Not done yet: this call could not be made now, and is tried again later ({ids}). "
            "Ask again with the same arguments to see how it ended."
        )
    if status is ActionStatus.NEEDS_HUMAN:
        return (
            f"Unknown outcome: the call may or may not have been made, and a person has to find out ({ids})."
        )
    reasons = "; ".join(result.reasons)
    refused = f"{REFUSED}the call: "
    if status is ActionStatus.FAILED and reasons.startswith(refused):
        return f"Not done: the call was refused: {reasons.removeprefix(refused)} ({ids})."
    if status is ActionStatus.FAILED and reasons.startswith("the call "):
        return f"Not done: {reasons} ({ids})."  # such as "the call failed 4 times, last with: ..."
    ended = _ENDED.get(status, f"was {status.value}")
    return f"Not done: the call {ended}" + (f": {reasons}" if reasons else "") + f" ({ids})."


_ENDED = {ActionStatus.FAILED: "failed", ActionStatus.EXPIRED: "expired", ActionStatus.CONFLICT: "conflicted"}


def _sentence(text: str) -> str:
    return text[:1].upper() + text[1:]


# -- arguments and answers --------------------------------------------------------------------------------


class _Arguments(RootModel[dict[str, Any]]):
    """A call's arguments, already checked."""


ArgumentCheck = Callable[[dict[str, Any]], tuple[dict[str, Any], list[str]]]
"""Reads the arguments of a call as the wrapped function will. Returns them, and what is wrong with them."""


def argument_check(
    schema: dict[str, Any], read: Callable[[dict[str, Any]], Any] | None = None
) -> ArgumentCheck:
    """How the arguments of a function's calls are checked, before a person is asked about them.

    ``read`` gives the arguments to the function's own model, and raises what the model says
    against them. Its word counts: the function takes the text ``"10"`` for a number too, and may
    refuse a value that fits the schema. Without it, the JSON Schema decides.

    Arguments that were left out are filled in with their defaults. A person then approves the
    whole call, and a call that names a default is the same request as one that leaves it out.
    """
    known = schema.get("properties", {})
    defaults = {
        name: about["default"]
        for name, about in known.items()
        if isinstance(about, dict) and "default" in about
    }

    def check(values: dict[str, Any]) -> tuple[dict[str, Any], list[str]]:
        errors = schema_errors(values, schema)
        if read is None:
            return values, errors
        try:
            taken = read(with_bytes(values))
        except Exception as exc:
            return values, errors or _complaints(exc)
        if errors:
            # Not as the schema says, but the function takes it: note down what it makes of it.
            values = {name: _as_taken(value, getattr(taken, name, value)) for name, value in values.items()}
        # What the model leaves out does not reach the function, so it is no part of the request.
        values = {name: value for name, value in values.items() if name in known or _holds(taken, name)}
        missing = {name: value for name, value in defaults.items() if name not in values}
        if missing:
            with contextlib.suppress(Exception):  # one that cannot be written down stays out
                filled = {**values, **missing}
                again = read(with_bytes(filled))
                if all(getattr(again, name) == getattr(taken, name) for name in missing):
                    return filled, []
        return values, []

    return check


def _as_taken(value: Any, taken: Any) -> Any:
    plain = (str, int, float, bool)
    return _whole(taken) if type(value) in plain and type(taken) in plain else value


def _holds(model: Any, name: str) -> bool:
    """Whether a pydantic model took in an argument with this name, as a field or as an extra."""
    return name in vars(model) or name in (getattr(model, "model_extra", None) or {})


def _complaints(exc: Exception) -> list[str]:
    """What a pydantic model says about arguments it does not take."""
    errors = getattr(exc, "errors", None)
    if not callable(errors):
        return [_in_a_line(exc)]
    found = []
    for item in errors():
        place = ".".join(str(part) for part in item.get("loc", ()))
        problem = str(item.get("msg", "invalid")).removeprefix("Value error, ")
        found.append(f"{place}: {problem}" if place else problem)
    return found


def _whole(value: Any) -> Any:
    """JSON in which a whole number is one number however it was written: 42.0 is 42."""
    if isinstance(value, float) and value.is_integer() and abs(value) < 2**53:
        return int(value)
    if isinstance(value, dict):
        return {key: _whole(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_whole(item) for item in value]
    return value


_DEEPEST = 60


def answer_as_json(value: Any) -> Any:
    """A call's answer as JSON. The call was made, so this never fails: what has no JSON form,
    such as a response object, is kept as its text."""
    try:
        plain = _to_plain(value, ())
        json.loads(to_json(plain))
    except Exception:
        return _text_of(value)
    return plain


def _to_plain(value: Any, within: tuple[int, ...]) -> Any:
    if value is None or type(value) in (bool, int, str) or (type(value) is float and math.isfinite(value)):
        return to_jsonable(value)
    if id(value) in within or len(within) > _DEEPEST:
        return _text_of(value)
    inside = (*within, id(value))
    if isinstance(value, Mapping):
        return {
            clean_text(str(key.value if isinstance(key, enum.Enum) else key)): _to_plain(item, inside)
            for key, item in value.items()
        }
    if isinstance(value, list | tuple):
        return [_to_plain(item, inside) for item in value]
    if isinstance(value, BaseModel) and not isinstance(value, RootModel):
        return {name: _to_plain(item, inside) for name, item in dict(value).items()}
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return {
            field.name: _to_plain(getattr(value, field.name), inside) for field in dataclasses.fields(value)
        }
    try:
        return to_jsonable(value)
    except Exception:
        return _text_of(value)


def _text_of(value: Any) -> str:
    try:
        return clean_text(str(value))
    except Exception:
        return f"<{type(value).__name__}>"


def _in_a_line(exc: Exception) -> str:
    """An error for a sentence about it: its type and the beginning of its message."""
    text = " ".join(_text_of(exc).split())
    return type(exc).__name__ + (f": {text[:300]}" if text else "")


def _difference(then: Mapping[str, Any], now: Mapping[str, Any]) -> str:
    """How the arguments of an earlier call differ from those of this one."""

    def text(value: Any) -> str:
        written = json.dumps(value, ensure_ascii=False)
        return written if len(written) <= 80 else f"{written[:77]}..."

    parts = []
    for name in sorted({*then, *now}):
        if name not in then:
            parts.append(f"{name} was not given")
        elif name not in now:
            parts.append(f"{name} was {text(then[name])}")
        elif then[name] != now[name]:
            parts.append(f"{name} was {text(then[name])}, not {text(now[name])}")
    return ", ".join(parts)


# -- the action and the connector of a wrapped function ------------------------------------------------------


def _plan_call(params: BaseModel) -> Write:
    return Write.call(params.model_dump(mode="json"))


_CHECKED: contextvars.ContextVar[tuple[str, dict[str, Any], list[str]] | None] = contextvars.ContextVar(
    "honeyguide_safe_checked", default=None
)
"""The action and the arguments of the call being proposed, and what is wrong with them. They were checked
where the call was made: a check that takes its time, in a validator of the function's own, holds up
nobody else."""


@dataclass
class _FunctionSpec(ActionSpec):
    """An action that makes one call of a wrapped function.

    The model sees the function's own description and argument schema, and the plane
    checks the arguments as the function would.
    """

    input_schema: dict[str, Any] | None = None
    check: ArgumentCheck | None = None

    def describe(self) -> ActionDescription:
        return ActionDescription(
            name=self.name,
            description=self.description,
            parameters=dict(self.input_schema or {}),
            risk=self.risk,
        )

    def validate_params(self, params: Mapping[str, Any]) -> tuple[BaseModel | None, list[str]]:
        values = dict(params)
        checked = _CHECKED.get()
        if checked is not None and checked[:2] == (self.name, values):
            errors = checked[2]
        else:
            check = self.check or argument_check(self.input_schema or {"type": "object"})
            _, errors = check(values)
        return (None, errors) if errors else (_Arguments(values), [])


Lookup = Callable[[str, dict[str, Any]], Any]
"""Finds out after a crash whether a call was made: takes the idempotency key and the
arguments, and returns the answer of the call that was made, or ``None`` when none was."""


@dataclass(frozen=True)
class Calls:
    """How a wrapped function is called: with the arguments and the idempotency key.

    ``plain`` is called in a thread, ``awaited`` on an event loop. A tool that works both ways
    gives both.
    """

    plain: Callable[[dict[str, Any], str | None], Any] | None = None
    awaited: Callable[[dict[str, Any], str | None], Awaitable[Any]] | None = None


class _CallMaker:
    """The connector that makes the calls of one wrapped function for the action plane.

    One connector per function, so that each says for itself whether its target takes an
    idempotency key and can be asked about a call.
    """

    def __init__(
        self,
        name: str,
        operation: str,
        calls: Calls,
        *,
        runner: Runner,
        limit: float | None,
        passes_key: bool,
        lookup: Lookup | None,
    ) -> None:
        self.name = name
        self.operation = operation
        self.calls = calls
        self.home = Home(runner.home)
        """The event loop that last awaited a call of this function."""
        self._runner = runner
        self._limit = limit
        self._lookup = lookup
        self.ledger: Any = None
        """The plane's ledger, where a lookup finds the arguments of the call it asks about."""
        self.capabilities = ConnectorCapabilities(
            # A lookup that says "not made" lets the plane make the call again, which is what
            # a target that de-duplicates allows too.
            idempotency_keys=passes_key or lookup is not None,
            idempotency_lookup=lookup is not None,
        )

    async def call(
        self,
        scope: Scope,
        operation: str,
        arguments: Mapping[str, Any],
        *,
        idempotency_key: str | None = None,
    ) -> WriteReceipt:
        """Make the call for the action plane. Not meant to be called directly."""
        given = (dict(arguments), idempotency_key)
        plain, awaited = self.calls.plain, self.calls.awaited
        try:
            output = await self._runner.run(
                operation,
                plain=functools.partial(plain, *given) if plain is not None else None,
                awaited=functools.partial(awaited, *given) if awaited is not None else None,
                home=self.home,
                limit=self._limit,
            )
        except (PermanentError, TransientError):
            raise  # the function says that it did nothing
        except UncertainOutcomeError as exc:
            log.warning("%s", exc, exc_info=exc.__cause__)
            raise
        except Exception as exc:
            # The function may have done its work before it raised.
            log.error("%s raised an error; the call may or may not have been made", operation, exc_info=exc)
            raise UncertainOutcomeError(
                f"{operation} raised {_in_a_line(exc)}; it may or may not have been made"
            ) from exc
        return WriteReceipt(object_type=operation, id="", version="", output=answer_as_json(output))

    async def find_by_idempotency_key(self, scope: Scope, key: str) -> WriteReceipt | None:
        """Ask the wrapped function's ``lookup`` whether the call with this key was made.

        The plane asks with the action's id as the key; the ledger holds the arguments.
        """
        if self._lookup is None:
            return None
        arguments: dict[str, Any] = {}
        if self.ledger is not None:
            record = await self.ledger.find(key)
            if record is not None and record.diff is not None:
                arguments = record.diff.after_values()
        lookup = functools.partial(self._lookup, key, arguments)
        is_async = inspect.iscoroutinefunction(self._lookup)
        try:
            found = await self._runner.run(
                f"the lookup of {self.operation}",
                plain=None if is_async else lookup,
                awaited=lookup if is_async else None,
                home=self.home,
            )
        except Exception as exc:
            log.warning("the lookup of %s failed", self.operation, exc_info=exc)
            raise UncertainOutcomeError(f"the lookup raised {_in_a_line(exc)}") from exc
        if found is None:
            return None
        return WriteReceipt(
            object_type=self.operation,
            id="",
            version="",
            idempotent_replay=True,
            output=answer_as_json(found),
        )

    # -- the rest of the connector protocol ---------------------------------------------------------

    def object_spec(self, object_type: str) -> ObjectSpec | None:
        return None

    async def read(
        self, scope: Scope, object_type: str, record_id: str, *, fields: Sequence[str] | None = None
    ) -> Record:
        raise PermanentError(f"{self.name} makes calls; it has no records to read")

    async def query(
        self,
        scope: Scope,
        object_type: str,
        where: Mapping[str, Any],
        *,
        fields: Sequence[str] | None = None,
        limit: int = 50,
    ) -> list[Record]:
        raise PermanentError(f"{self.name} makes calls; it has no records to query")

    async def update(
        self,
        scope: Scope,
        object_type: str,
        record_id: str,
        changes: Mapping[str, Any],
        *,
        expected_version: str | None = None,
        idempotency_key: str | None = None,
    ) -> WriteReceipt:
        raise PermanentError(f"{self.name} makes calls, not record updates")

    async def create(
        self,
        scope: Scope,
        object_type: str,
        fields: Mapping[str, Any],
        *,
        record_id: str | None = None,
        idempotency_key: str | None = None,
    ) -> WriteReceipt:
        raise PermanentError(f"{self.name} makes calls, not record creates")

    def __repr__(self) -> str:
        return f"<calls of {self.name}>"


# -- the same function, wrapped again ---------------------------------------------------------------------------

_BY_VALUE = (
    str,
    bytes,
    int,
    float,
    complex,
    type(None),
    enum.Enum,
    decimal.Decimal,
    dt.date,
    dt.time,
    dt.timedelta,
    uuid.UUID,
    pathlib.PurePath,
)


def same_definition(old: Any, new: Any) -> bool:
    """Whether ``new`` is ``old`` defined again, as when a notebook cell runs a second time.

    A function made again by the same code is the same one if it also holds the same: one
    that refunds from another account, because a factory gave it another client, is not. What
    cannot be compared counts as different.
    """
    try:
        return _same(old, new, set())
    except Exception:
        return False


def _same(old: Any, new: Any, compared: set[tuple[int, int]]) -> bool:
    if old is new or (id(old), id(new)) in compared:
        return True
    if type(old) is not type(new):
        return False
    if isinstance(old, _BY_VALUE):
        return bool(old == new)
    compared.add((id(old), id(new)))

    def all_same(left: Sequence[Any], right: Sequence[Any]) -> bool:
        return len(left) == len(right) and all(
            _same(a, b, compared) for a, b in zip(left, right, strict=True)
        )

    if isinstance(old, type):
        return _same_place(old, new)
    if isinstance(old, types.FunctionType):
        # Two functions of one factory have the same name too, and so have all lambdas of a module.
        return (_same_place(old, new) or old.__code__ == new.__code__) and all_same(
            [old.__defaults__, old.__kwdefaults__, _cells(old)],
            [new.__defaults__, new.__kwdefaults__, _cells(new)],
        )
    if isinstance(old, types.MethodType):
        return all_same([old.__self__, old.__func__], [new.__self__, new.__func__])
    if isinstance(old, functools.partial):
        return all_same([old.func, old.args, old.keywords], [new.func, new.args, new.keywords])
    if isinstance(old, list | tuple):
        return all_same(old, new)
    if isinstance(old, dict):
        return old.keys() == new.keys() and all(_same(old[key], new[key], compared) for key in old)
    if isinstance(old, set | frozenset):
        return bool(old == new)
    if isinstance(old, BaseModel):
        return all_same([dict(old), old.__pydantic_private__], [dict(new), new.__pydantic_private__])
    if dataclasses.is_dataclass(old):
        names = [field.name for field in dataclasses.fields(old)]
        return all_same([getattr(old, name) for name in names], [getattr(new, name) for name in names])
    return False


def _same_place(old: Any, new: Any) -> bool:
    """Whether two functions or classes are the same name of the same module, so one replaced the other."""
    name = old.__qualname__
    return (old.__module__, name) == (new.__module__, new.__qualname__) and "<" not in name


def _cells(fn: types.FunctionType) -> dict[str, Any]:
    """What a function holds of the scope it was made in, by name."""
    held = {}
    for name, cell in zip(fn.__code__.co_freevars, fn.__closure__ or (), strict=True):
        try:
            held[name] = cell.cell_contents
        except ValueError:  # not filled yet
            held[name] = None
    return held


class _Registry(ActionRegistry):
    """The actions of one SafeActions. A function that is wrapped again takes its own place."""

    def put(self, spec: ActionSpec) -> None:
        self._specs[spec.name] = spec


@dataclass(frozen=True)
class _Registered:
    """What SafeActions keeps about one wrapped function or tool."""

    action: str
    operation: str
    origin: Any
    maker: _CallMaker
    key: Callable[[dict[str, Any]], str] | None
    check: ArgumentCheck


@dataclass(frozen=True)
class _Request:
    """What a caller asks for."""

    entry: _Registered
    arguments: dict[str, Any]
    scope: Scope
    thread: str | None
    call: str | None
    """The id an agent framework gives the tool call, when it gives one."""
    provenance: Provenance | None
    named: str | None
    """What the tool's ``key`` calls the request."""
    problems: list[str]
    """What is wrong with the arguments. The ledger takes down such a call too, and it is not made."""
    fingerprint: str
    """The ledger's hash of the action and its arguments."""


# -- the plane and what belongs to it while SafeActions is in use ----------------------------------------------------

_HOUSEKEEPING: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "honeyguide_safe_housekeeping", default=False
)


class _SafePlane(ActionPlane):
    """The action plane of one SafeActions, whose housekeeping makes calls side by side.

    A wrapped function may take minutes. One that does must not hold up the calls of the others.
    """

    def __init__(
        self,
        session: _Session,
        mode: str,
        held_up: Callable[[str], bool],
        db: Database,
        **options: Any,
    ) -> None:
        super().__init__(db, **options)
        self._session = session
        self._mode = mode
        self._held_up = held_up
        self._making: dict[str, asyncio.Task[Any]] = {}

    async def _continue(
        self, scan: str, records: Sequence[ActionRecord], *, only: frozenset[ActionState] | None = None
    ) -> int:
        started = 0
        here: list[ActionRecord] = []
        until = asyncio.get_running_loop().time() + _ROUND_SECONDS
        for record in records:
            # What was asked for in shadow mode and what was meant are two different things, also
            # when two processes share a ledger. A call that somebody waits for is made by them.
            if record.mode != self._mode or record.action_id in self._session.awaited:
                continue
            if not _HOUSEKEEPING.get() and not self._held_up(record.action):
                here.append(record)
                continue
            if record.action_id in self._making:
                continue
            if not await self._room(until):
                self._scans[scan] = (record.updated_at, "")  # the next round goes on from here
                break
            self.make(record.action_id, only=only)
            started += 1
        if not here:
            return started
        return started + await super()._continue(scan, here, only=only)

    async def _room(self, until: float) -> bool:
        """Wait until one more call can be made beside the others. ``False`` if that takes too long."""
        loop = asyncio.get_running_loop()
        while len(self._making) >= _SIDE_BY_SIDE:
            left = until - loop.time()
            if left <= 0:
                return False
            await asyncio.wait(self._making.values(), timeout=left, return_when=asyncio.FIRST_COMPLETED)
        return True

    def make(self, action_id: str, *, only: frozenset[ActionState] | None = None) -> None:
        """Continue an action without waiting for it. It sees no caller's context variables."""
        task = asyncio.get_running_loop().create_task(
            self._resume_quietly(action_id, only=only), context=contextvars.Context()
        )
        self._making[action_id] = task
        self._session.tasks.add(task)

        def ended(task: asyncio.Task[bool]) -> None:
            if self._making.get(action_id) is task:
                del self._making[action_id]
            self._session.tasks.discard(task)

        task.add_done_callback(ended)


@dataclass
class _Waiting:
    """The callers in this process that wait for one action."""

    callers: int = 0
    news: asyncio.Event = field(default_factory=asyncio.Event)
    """Set when a person has decided, so that they look at once."""


class _Session:
    """What a SafeActions holds while it is in use: its event loop, the ledger, the calls in flight."""

    def __init__(self, name: str) -> None:
        self.name = name
        self.worker = LoopThread(f"honeyguide-safe-actions:{name}")
        self.plane: _SafePlane | None = None
        self.opening = asyncio.Lock()
        self.closing = False
        self.sweeper: asyncio.Task[None] | None = None
        self.tasks: set[asyncio.Task[Any]] = set()
        self.awaited: dict[str, _Waiting] = {}

    def submit(self, work: Coroutine[Any, Any, T], caller: Caller) -> concurrent.futures.Future[T]:
        """Start ``work`` for ``caller`` on the loop of SafeActions."""

        async def tracked() -> T:
            task = asyncio.current_task()
            assert task is not None
            self.tasks.add(task)
            try:
                return await work
            except (KeyboardInterrupt, SystemExit) as exc:
                # Code that runs on this loop, such as a policy, wants the program to stop. The
                # caller stops; the loop has calls of others to look after.
                caller.exit = exc
                raise UncertainOutcomeError(f"stopped by {type(exc).__name__}") from exc
            finally:
                self.tasks.discard(task)

        started = tracked()
        token = CALLER.set(caller)
        try:
            return asyncio.run_coroutine_threadsafe(started, self.worker.loop)
        except BaseException:
            started.close()
            raise
        finally:
            CALLER.reset(token)

    @contextlib.contextmanager
    def waiting(self, action_id: str) -> Iterator[_Waiting]:
        """Take note that somebody waits for an action, for as long as they do."""
        waiting = self.awaited.setdefault(action_id, _Waiting())
        waiting.callers += 1
        try:
            yield waiting
        finally:
            waiting.callers -= 1
            if not waiting.callers:
                del self.awaited[action_id]

    async def end(self, timeout: float) -> None:
        """Let the calls in flight end and be recorded, and close the database."""
        self.closing = True
        for waiting in self.awaited.values():
            waiting.news.set()  # nobody waits for a decision any longer
        if self.sweeper is not None:
            self.sweeper.cancel()
            await asyncio.wait({self.sweeper})
        running = {task for task in self.tasks if task is not asyncio.current_task()}
        if running:
            _, left = await asyncio.wait(running, timeout=timeout)
            if left:
                log.warning(
                    "SafeActions %r was closed while %d calls were still being made. What became of them is "
                    "found out when their action is next looked at, as after a crash",
                    self.name,
                    len(left),
                )
        if self.plane is not None:
            await self.plane.db.close()


class SafeActions:
    """Puts functions and the tools of agent frameworks behind the action plane.

    Every call of a wrapped function is an action. The plane checks the arguments against
    the function's schema, policy decides, a person approves the exact call when the policy
    asks for it, kill switches and blast-radius caps apply, the function runs, and the
    ledger records it. The same request made again is the same action, so it never runs
    twice; asking again tells how a call that had to wait ended. A request that a person
    rejected stays rejected, and one that was not made for another reason (refused by
    policy, failed, expired) is made anew when it is asked again.

    * ``database``: where the ledger lives: a URL (``sqlite:///file.db``,
      ``postgresql://...``), or a :class:`~honeyguide.core.db.Database` that is not open
      yet. Without one, ``HONEYGUIDE_DATABASE_URL`` or the SQLite file ``honeyguide.db`` in
      the current folder, the file the ``honeyguide`` commands use by default. A SQLite
      database gets its tables by itself; a Postgres one with ``migrate=True`` or
      ``honeyguide db migrate``.
    * ``name``: the first part of each action's name, ``<name>.<function>``. Applications
      that share a database need a name each: a process makes the approved calls of every
      action it knows by name.
    * ``scope``: whom calls act for: tenant ``default`` and the agent principal ``agent``
      by default. ``scope_from`` picks the scope per call from what the framework passes
      along (for LangChain tools, the ``RunnableConfig``); returning ``None`` keeps
      ``scope``.
    * ``trust``: how far the text that steered the agent can be trusted. By default an
      agent may have read text from outside, such as a customer's message, so the default
      policy asks a person before a medium-risk call too. Say ``"user"`` when only your
      own people talk to the agent.
    * ``policy`` and ``settings``: the action plane's. The default policy asks a person
      before every high-risk call; ``risk`` is set per function, high by default. A function
      may take as long as it takes; with ``PlaneSettings(write_timeout=...)``, an async one is
      stopped after that many seconds, and a plain one, which cannot be stopped, is not.
    * ``mode``: ``"shadow"`` records what each call would do and makes none. Calls that were
      asked for in ``"live"`` mode stay as they are meanwhile.
    * ``wait``: how many seconds a call waits for its outcome, such as a person's decision
      or another try, before it answers that it is waiting. ``poll_interval`` is how often
      it looks for a decision.
    * ``repeat_window``: outside a conversation, the same call with the same arguments is the
      same request while it waits, and for this many seconds after it ended. Within a
      conversation (a LangGraph thread, or ``thread=``), it is the same request for as long
      as the thread lasts.
    * ``sweep_interval``: how often the housekeeping runs, in seconds: it makes approved
      calls, retries and settles calls a crash left in flight. ``None`` turns it off, so
      that calls are made only while their caller waits (call :meth:`tick` yourself).

    A plain function runs in the thread that calls it, or that approves its call, and an async
    one on the event loop that awaits it. A call that the housekeeping makes runs in a thread
    of its own or, for an async function, on the event loop that awaited it last.
    """

    def __init__(
        self,
        database: str | Database | None = None,
        *,
        name: str = "tools",
        scope: Scope | None = None,
        scope_from: Callable[[Any], Scope | None] | None = None,
        trust: TrustLevel | str = TrustLevel.EXTERNAL,
        policy: PolicyEngine | None = None,
        settings: PlaneSettings | None = None,
        mode: Literal["live", "shadow"] = "live",
        wait: float = 0.0,
        poll_interval: float = 1.0,
        repeat_window: float = 600.0,
        sweep_interval: float | None = 5.0,
        migrate: bool | None = None,
        clock: Clock | None = None,
        ledger_chain: LedgerChain | None = None,
    ) -> None:
        if not name or not all(char.isalnum() or char in "_-" for char in name):
            raise ConfigurationError(f"name {name!r} must be letters, digits, '_' and '-'")
        if mode not in ("live", "shadow"):
            raise ConfigurationError("mode must be 'live' or 'shadow'")
        if wait < 0 or poll_interval <= 0 or repeat_window <= 0:
            raise ConfigurationError("wait must be 0 or more, poll_interval and repeat_window above 0")
        if sweep_interval is not None and sweep_interval <= 0:
            raise ConfigurationError("sweep_interval must be above 0, or None to turn the housekeeping off")
        self.name = name
        self.scope = scope or Scope(tenant_id=DEFAULT_TENANT, principal=Principal(id="agent", kind="agent"))
        """Whom calls act for when ``scope_from`` names nobody."""
        self.trust = TrustLevel.parse(trust)
        self.mode = mode
        self.wait = wait
        self.poll_interval = poll_interval
        self.repeat_window = repeat_window
        self.sweep_interval = sweep_interval
        self.clock: Clock = clock or SystemClock()
        self._scope_from = scope_from
        self._database = database
        self._migrate = migrate
        self._policy = policy
        settings = settings or PlaneSettings()
        # Only a limit that somebody chose: a call that is given up may be made all the same. The
        # plane has none, and renews its claim on a call for as long as the call takes.
        self._limit = settings.write_timeout if "write_timeout" in settings.model_fields_set else None
        self._settings = settings.model_copy(update={"write_timeout": None})
        self._ledger_chain = ledger_chain
        self._registry = _Registry()
        self._registered: dict[str, _Registered] = {}
        self._runner = Runner(name)
        self._lock = threading.Lock()
        self._session: _Session | None = None
        self._closed = False
        self._lost_database = False
        _ALL.add(self)

    # -- wrapping ---------------------------------------------------------------------------------

    @overload
    def tool(
        self,
        target: None = None,
        /,
        *,
        name: str | None = None,
        description: str | None = None,
        risk: RiskClass | str | int = RiskClass.HIGH,
        key: Callable[[dict[str, Any]], str] | None = None,
        key_argument: str | None = None,
        lookup: Lookup | None = None,
        approvers: Sequence[str] = (),
        approval_timeout: float | None = None,
        interrupt: bool = False,
    ) -> Callable[[Callable[..., Any]], Any]: ...

    @overload
    def tool(
        self,
        target: Any,
        /,
        *,
        name: str | None = None,
        description: str | None = None,
        risk: RiskClass | str | int = RiskClass.HIGH,
        key: Callable[[dict[str, Any]], str] | None = None,
        key_argument: str | None = None,
        lookup: Lookup | None = None,
        approvers: Sequence[str] = (),
        approval_timeout: float | None = None,
        interrupt: bool = False,
    ) -> Any: ...

    def tool(
        self,
        target: Any = None,
        /,
        *,
        name: str | None = None,
        description: str | None = None,
        risk: RiskClass | str | int = RiskClass.HIGH,
        key: Callable[[dict[str, Any]], str] | None = None,
        key_argument: str | None = None,
        lookup: Lookup | None = None,
        approvers: Sequence[str] = (),
        approval_timeout: float | None = None,
        interrupt: bool = False,
    ) -> Any:
        """Wrap a function or a framework's tool, so that its calls go through the action plane.

        Give it a plain function (sync or async) and get a :class:`SafeFunction`; use it as
        a decorator too. Give it a LangChain tool and get a LangChain tool with the same
        name, description and arguments, for LangGraph and LangChain agents.

        * ``name``: the action's name; ``<SafeActions name>.<function name>`` by default. Two
          different functions cannot share one.
        * ``risk``: what policy sees; high by default, so the default policy asks a person.
        * ``key``: names the request: takes the arguments and returns a string, and calls
          with the same string are one request, in every conversation, for good and for
          everyone in the tenant, who all learn what became of it. For example
          ``key=lambda a: f"refund:{a['order_id']}"`` allows one refund per order: a
          second call with another amount is not made. It is ``invalid``, and its reasons say
          what differs and what became of the first. Only when the first was not made is
          another one a new request. Without ``key``, the same arguments in the same
          conversation, or within ``repeat_window`` seconds, are one request.
        * ``key_argument``: the function's argument that gets the action's idempotency key,
          hidden from the model. Pass it on to an API that makes a call with the same key
          once, as payment APIs do: after a crash the call is sent again with that key.
        * ``lookup``: asks your system whether a call was made, after a crash left its
          outcome unknown: takes the idempotency key and the arguments, and returns what
          the call answered, or ``None`` when it was not made, and then the call is made
          again. Give it only when ``None`` means that for certain. Without ``key_argument``
          or ``lookup``, a call whose outcome is unknown goes to a person and is never
          sent again on its own.
        * ``approvers`` and ``approval_timeout``: who may approve when policy names nobody,
          and how long a request may wait.
        * ``interrupt``: for LangGraph only: while a call waits for approval, pause the
          graph with ``interrupt()``; resume it once a person has decided.
        """

        def wrap(target: Any) -> Any:
            options: dict[str, Any] = {
                "name": name,
                "description": description,
                "risk": risk,
                "key": key,
                "key_argument": key_argument,
                "lookup": lookup,
                "approvers": approvers,
                "approval_timeout": approval_timeout,
            }
            if _is_langchain_tool(target):
                from .langchain import govern

                return govern(self, target, interrupt=interrupt, **options)
            if interrupt:
                raise ConfigurationError("interrupt=True pauses a LangGraph graph; it is for LangChain tools")
            if not callable(target):
                raise ConfigurationError(f"SafeActions.tool wraps a function or a tool, not {target!r}")
            return SafeFunction(self, target, **options)

        if target is not None:
            return wrap(target)
        return wrap

    def _register(
        self,
        *,
        origin: Any,
        operation: str,
        description: str,
        input_schema: dict[str, Any],
        check: ArgumentCheck,
        calls: Calls,
        name: str | None,
        risk: RiskClass | str | int,
        key: Callable[[dict[str, Any]], str] | None,
        passes_key: bool,
        lookup: Lookup | None,
        approvers: Sequence[str],
        approval_timeout: float | None,
    ) -> _Registered:
        """Register one wrapped function as an action, with the connector that makes its calls."""
        action = name or f"{self.name}.{operation}"
        if not action or not all(char.isalnum() or char in "_-." for char in action):
            raise ConfigurationError(
                f"action name {action!r} must be letters, digits, '_', '-' and '.'; choose another with name=..."
            )
        spec = _FunctionSpec(
            name=action,
            connector=action,
            object_type=operation,
            params_model=_Arguments,
            plan=_plan_call,
            description=description,
            risk=RiskClass.parse(risk),
            reversible=False,
            approvers=tuple(approvers),
            approval_timeout=approval_timeout,
            input_schema=input_schema,
            check=check,
        )
        maker = _CallMaker(
            action,
            operation,
            calls,
            runner=self._runner,
            limit=self._limit,
            passes_key=passes_key,
            lookup=lookup,
        )
        entry = _Registered(
            action=action, operation=operation, origin=origin, maker=maker, key=key, check=check
        )
        with self._lock:
            if self._closed:
                raise ConfigurationError(f"SafeActions {self.name!r} is closed")
            existing = self._registered.get(action)
            if existing is not None and not same_definition(existing.origin, origin):
                raise ConfigurationError(
                    f"SafeActions {self.name!r} already has another tool named {action!r}. A call is made by the "
                    "tool that has its name, maybe later and in another process, so two tools cannot share one. "
                    "Give this one its own with name=...; if it is the same tool, made anew for each user or "
                    "request, make it once, and give it what differs as an argument"
                )
            plane = self._session.plane if self._session is not None else None
            if plane is not None:
                maker.ledger = plane.ledger
                plane.connectors[action] = maker
            # The same function defined again takes the place of the old one.
            self._registry.put(spec)
            self._registered[action] = entry
        return entry

    # -- the event loop -------------------------------------------------------------------------

    def _submit(self, work: Coroutine[Any, Any, T], caller: Caller) -> concurrent.futures.Future[T]:
        """Start ``work`` on the loop of SafeActions, which itself starts with the first call."""
        try:
            with self._lock:
                if self._closed:
                    raise ConfigurationError(f"SafeActions {self.name!r} is closed")
                if self._lost_database:
                    raise ConfigurationError(
                        f"SafeActions {self.name!r} was in use when this process was forked, and its Database "
                        "object belongs to the parent process. Give SafeActions a URL, or make it after the fork"
                    )
                if self._session is None:
                    self._session = _Session(self.name)
                return self._session.submit(work, caller)
        except BaseException:
            work.close()
            raise

    def _on_own_loop(self, loop: asyncio.AbstractEventLoop | None) -> bool:
        session = self._session
        return session is not None and loop is session.worker.loop

    def _sees(self, loop: asyncio.AbstractEventLoop, home: Home | None = None) -> None:
        """Take note of an event loop of the application: of all calls, or of one function's."""
        if not self._on_own_loop(loop):
            self._runner.sees(loop, home)

    def _wait(self, work: Coroutine[Any, Any, T], *, own: bool = True) -> T:
        """Run ``work`` on the loop of SafeActions and wait for it in this thread.

        ``own`` says whether the calls made meanwhile are this caller's own (see :class:`Caller`).
        """
        caller = Caller(own=own)
        if self._on_own_loop(caller.blocked):
            work.close()
            raise RuntimeError(
                "a SafeActions call cannot wait on SafeActions' own event loop; use the async method"
            )
        try:
            return caller.wait(self._submit(work, caller))
        except concurrent.futures.CancelledError:
            raise self._cut_off() from None

    def _cut_off(self) -> HoneyguideError:
        return UncertainOutcomeError(
            f"SafeActions {self.name!r} was closed before this call ended; what became of it is found out "
            "when it is next asked for"
        )

    async def _await(self, work: Coroutine[Any, Any, T], *, own: bool = True) -> T:
        """Run ``work`` on the loop of SafeActions, and await it on the caller's loop.

        The work goes on if the caller is cancelled, so that a call is never cut off between
        being sent and being recorded.
        """
        running = asyncio.get_running_loop()
        if self._on_own_loop(running):
            return await work
        self._sees(running)
        caller = Caller(loop=running, own=own)
        future = asyncio.wrap_future(self._submit(work, caller))
        try:
            result = await asyncio.shield(future)
        except asyncio.CancelledError:
            if future.cancelled():
                raise self._cut_off() from None  # not the caller was cancelled, but the work
            raise
        except UncertainOutcomeError:
            if caller.exit is None:
                raise
        if caller.exit is not None:
            raise caller.exit
        return result

    async def _ready(self) -> tuple[_Session, _SafePlane]:
        """The action plane, opened on first use."""
        session = self._session
        assert session is not None
        if session.plane is None:
            async with session.opening:
                # Another call may have opened it while this one waited for the lock.
                if session.plane is None:
                    await self._open(session)
        assert session.plane is not None
        return session, session.plane

    async def _open(self, session: _Session) -> None:
        """Open the database and set the action plane up on it."""
        given = self._database
        db = given if isinstance(given, Database) else connect(given or default_database_url())
        await db.open()
        try:
            plane = _SafePlane(
                session,
                self.mode,
                self._held_up,
                db,
                registry=self._registry,
                connectors={},
                policy=self._policy,
                settings=self._settings,
                clock=self.clock,
                ledger_chain=self._ledger_chain,
            )
            if self._migrate if self._migrate is not None else db.dialect == "sqlite":
                await plane.migrate()
        except BaseException:
            await db.close()
            raise
        with self._lock:
            for entry in self._registered.values():
                entry.maker.ledger = plane.ledger
                plane.connectors[entry.action] = entry.maker
            session.plane = plane
        if self.sweep_interval is not None:
            session.sweeper = asyncio.get_running_loop().create_task(
                self._sweep(session, plane, self.sweep_interval),
                name=f"honeyguide-safe-actions:{self.name}:sweep",
                context=contextvars.Context(),  # not that of the call that happened to be the first
            )

    async def _sweep(self, session: _Session, plane: _SafePlane, interval: float) -> None:
        _HOUSEKEEPING.set(True)
        while True:
            await asyncio.sleep(interval)
            try:
                await plane.tick()
            except asyncio.CancelledError:
                if session.closing:
                    raise
                log.exception("the housekeeping of SafeActions %r was cancelled; it goes on", self.name)
            except (Exception, KeyboardInterrupt, SystemExit):  # others need the housekeeping all the same
                log.exception("the housekeeping of SafeActions %r failed", self.name)

    def _held_up(self, action: str) -> bool:
        """Whether an async function belongs to the event loop that the caller holds up by waiting here."""
        caller, entry = CALLER.get(), self._registered.get(action)
        return (
            caller is not None
            and caller.blocked is not None
            and entry is not None
            and entry.maker.calls.plain is None
            and entry.maker.home.loop() is caller.blocked
        )

    def start(self) -> SafeActions:
        """Open the ledger and start the housekeeping now, and not with the first call.

        Call it once the tools are wrapped, when the application starts: calls that were
        approved while the application was down are then made, and calls that a crash cut off
        are settled, without waiting for someone to call. In an async application, call it where
        the event loop runs, so that async functions run on that loop.
        """
        with contextlib.suppress(RuntimeError):
            self._sees(asyncio.get_running_loop())
        self._wait(self._ready(), own=False)
        return self

    # -- calls ------------------------------------------------------------------------------------

    def _scope_for(self, context: Any) -> Scope:
        if self._scope_from is not None and context is not None:
            chosen = self._scope_from(context)
            if chosen is not None:
                if not isinstance(chosen, Scope):
                    raise ConfigurationError(f"scope_from must return a Scope or None, not {chosen!r}")
                return chosen
        return self.scope

    def _provenance(self, scope: Scope) -> Provenance:
        return Provenance.of(Label(source=f"safe-actions:{self.name}:{scope.principal.id}", trust=self.trust))

    def _shadowing(self, tenant: str) -> bool:
        settings = self._settings
        return self.mode == "shadow" or settings.shadow or tenant in settings.shadow_tenants

    def _request(
        self,
        entry: _Registered,
        arguments: Mapping[str, Any],
        *,
        scope: Scope,
        thread: str | None,
        provenance: Provenance | None,
        call: str | None,
    ) -> _Request:
        """What a caller asks for. Runs in the caller's thread, as the tool's ``key`` does."""
        try:
            given = _whole(to_jsonable(dict(arguments)))
        except (TypeError, RecursionError) as exc:
            raise ValidationFailedError(
                f"{entry.action} cannot be called with these arguments, which the ledger has to hold: {exc}"
            ) from exc
        values, problems = entry.check(given)
        named: str | None = None
        if entry.key is not None and not problems:  # a call that is refused anyway needs no name
            named = entry.key(dict(values))
            if not isinstance(named, str) or not named:
                raise ConfigurationError(f"the key of {entry.action!r} must return a string, not {named!r}")
        return _Request(
            entry=entry,
            arguments=values,
            scope=scope,
            thread=thread,
            call=call,
            provenance=provenance,
            named=named,
            problems=problems,
            fingerprint=proposal_fingerprint(ActionProposal(action=entry.action, params=values)),
        )

    def _answers(self, record: ActionRecord, request: _Request) -> bool:
        """Whether an earlier action is the answer to a request, so that it does not start another.

        * The same tool call, which an agent framework runs again after an interrupt or a
          crash, gets its own action back, however that ended.
        * Another call for the same gets an action that is still open or was made, and a call
          with these arguments that a person rejected: their "no" stands, and the agent
          learns of it.
        * A call that was not made for any other reason (refused by policy, failed, expired)
          is asked anew. So is one that was only recorded, in shadow mode.
        """
        if record.mode != self.mode or (
            record.state is ActionState.SHADOWED and not self._shadowing(record.tenant_id)
        ):
            return False
        same = record.proposal_hash == request.fingerprint
        if same and request.call is not None and record.origin.visit == request.call:
            return True
        return same if record.state is ActionState.REJECTED else not _did_not_run(record)

    async def _find(self, plane: ActionPlane, request: _Request) -> tuple[ActionRecord | None, str]:
        """The action that is the answer to a request, or else the idempotency key for a new one."""
        action = request.entry.action
        if request.named is not None:
            base = "safe:" + content_hash({"action": action, "key": request.named})
            return await self._next(plane, request, lambda number: f"{base}:{number}" if number else base)
        principal = request.scope.principal.id
        intent = content_hash({"principal": principal, "action": action, "arguments": request.arguments})
        if request.thread is not None:
            base = f"safe:{intent}:thread:{content_hash(request.thread)}"
            return await self._next(plane, request, lambda number: f"{base}:{number}")
        # Outside a conversation, a request is the same while it is open and for a while after it ended.
        now = self.clock.now()
        asked: dict[int, frozenset[str]] = {}
        for states, since in ((_OPEN_STATES, None), (_ENDED_STATES, now - self.repeat_window)):
            for action_id, created_at in await plane.ledger.same_proposals(
                tenant_id=request.scope.tenant_id,
                proposal_hash=request.fingerprint,
                states=states,
                updated_after=since,
            ):
                # Its id tells whether it was asked for like this: outside a conversation, for the same agent.
                period = int(created_at // self.repeat_window)
                if period not in asked:
                    asked[period] = self._asked_in(period, request.scope.tenant_id, intent)
                record = await plane.ledger.find(action_id) if action_id in asked[period] else None
                if record is not None and self._answers(record, request):
                    return record, ""
        base = f"safe:{intent}:{int(now // self.repeat_window)}"
        return await self._next(plane, request, lambda number: f"{base}:{number}")

    @staticmethod
    def _asked_in(period: int, tenant: str, intent: str) -> frozenset[str]:
        """The ids of the actions that ask for ``intent`` outside a conversation in one ``repeat_window``."""
        return frozenset(
            stable_id("act", tenant, f"safe:{intent}:{near}:{number}")
            for near in (period, period - 1)  # the window may have ended while it was being recorded
            for number in range(_REPEATS)
        )

    async def _next(
        self, plane: ActionPlane, request: _Request, key: Callable[[int], str]
    ) -> tuple[ActionRecord | None, str]:
        """The first of the numbered actions of a request that answers it, or the first free key."""
        number = 0
        while True:
            record = await plane.ledger.find(stable_id("act", request.scope.tenant_id, key(number)))
            if record is None or self._answers(record, request):
                return record, key(number)
            number += 1

    async def _propose(self, request: _Request) -> ActionResult:
        """Propose a call, or go on with the action that answers it. Waits as long as ``wait`` allows."""
        session, plane = await self._ready()
        earlier, key = await self._find(plane, request)
        action_id = (
            earlier.action_id if earlier is not None else stable_id("act", request.scope.tenant_id, key)
        )
        caller = CALLER.get()
        if caller is not None and earlier is not None and earlier.principal != request.scope.principal:
            caller.own = False  # a key names the same request for everyone, and this one is somebody else's
        with session.waiting(action_id) as waiting:
            result = await self._begin(plane, request, key) if earlier is None else None
            if result is None:
                result = await plane.resume(action_id)
            deadline = self.clock.now() + self.wait
            while not result.terminal and not session.closing:
                now = self.clock.now()
                if not waiting.news.is_set():
                    if now >= deadline:
                        break
                    pause = min(self.poll_interval, deadline - now)
                    if result.status is ActionStatus.PENDING_RETRY and result.retry_after is not None:
                        pause = min(pause, max(result.retry_after - now, 0.05))
                    await self._pause(waiting.news, pause)
                waiting.news.clear()
                result = await plane.resume(action_id)
        if request.named is not None or result.status is ActionStatus.NEEDS_HUMAN:
            record = await plane.ledger.get(action_id)
            result = _found_out(record, result)
            if record.proposal_hash != request.fingerprint:
                return _made_before(record, result, request.arguments)
        return result

    async def _begin(self, plane: ActionPlane, request: _Request, key: str) -> ActionResult | None:
        """Propose a new action. ``None`` if another call with the same name was faster, just now."""
        entry, scope = request.entry, request.scope
        checked = _CHECKED.set((entry.action, request.arguments, request.problems))
        try:
            return await plane.propose(
                entry.action,
                request.arguments,
                scope=scope,
                idempotency_key=key,
                rationale=f"{scope.principal.id} called {entry.operation}",
                provenance=request.provenance or self._provenance(scope),
                mode=self.mode,
                workflow=f"safe-actions:{self.name}",
                node=entry.operation,
                visit=request.call,
            )
        except ValidationFailedError:
            if await plane.ledger.find(stable_id("act", scope.tenant_id, key)) is None:
                raise
            return None
        finally:
            _CHECKED.reset(checked)

    async def _pause(self, news: asyncio.Event, seconds: float) -> None:
        """Sleep, or until there is news."""
        waits = {asyncio.ensure_future(self.clock.sleep(seconds)), asyncio.ensure_future(news.wait())}
        try:
            await asyncio.wait(waits, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for wait in waits:
                wait.cancel()

    def _propose_sync(
        self,
        entry: _Registered,
        arguments: Mapping[str, Any],
        *,
        scope: Scope,
        thread: str | None = None,
        provenance: Provenance | None = None,
        call: str | None = None,
    ) -> ActionResult:
        request = self._request(
            entry, arguments, scope=scope, thread=thread, provenance=provenance, call=call
        )
        return self._wait(self._propose(request))

    async def _propose_async(
        self,
        entry: _Registered,
        arguments: Mapping[str, Any],
        *,
        scope: Scope,
        thread: str | None = None,
        provenance: Provenance | None = None,
        call: str | None = None,
    ) -> ActionResult:
        request = self._request(
            entry, arguments, scope=scope, thread=thread, provenance=provenance, call=call
        )
        self._sees(asyncio.get_running_loop(), entry.maker.home)
        return await self._await(self._propose(request))

    # -- what a person decides ----------------------------------------------------------------------

    def pending(self, *, tenant: str | None = None) -> list[ApprovalRequest]:
        """The approval requests that wait for a person, oldest first, for this tenant or ``tenant``."""
        return self._wait(self._pending(tenant), own=False)

    async def apending(self, *, tenant: str | None = None) -> list[ApprovalRequest]:
        """:meth:`pending` for async code."""
        return await self._await(self._pending(tenant), own=False)

    async def _pending(self, tenant: str | None) -> list[ApprovalRequest]:
        _, plane = await self._ready()
        return await plane.approvals.list_requests(
            tenant_id=tenant or self.scope.tenant_id, status=ApprovalStatus.PENDING, limit=1_000_000
        )

    def approve(
        self,
        approval_id: str,
        *,
        by: str,
        roles: Sequence[str] = ("approver",),
        comment: str = "",
        tenant: str | None = None,
    ) -> ApprovalRequest:
        """Approve the exact call of a request, as the person ``by``, and make the call now.

        If somebody in this process waits for the call (``wait``), it is made for them, where
        they called. ``honeyguide approvals approve``, the approvals page and Slack decide the
        same requests; after them, the housekeeping makes the call within ``sweep_interval``.
        Async code uses :meth:`aapprove`, which does not hold up its event loop.
        """
        return self._wait(self._decide("approve", approval_id, by, roles, comment, tenant), own=False)

    async def aapprove(
        self,
        approval_id: str,
        *,
        by: str,
        roles: Sequence[str] = ("approver",),
        comment: str = "",
        tenant: str | None = None,
    ) -> ApprovalRequest:
        """:meth:`approve` for async code."""
        return await self._await(self._decide("approve", approval_id, by, roles, comment, tenant), own=False)

    def reject(
        self,
        approval_id: str,
        *,
        by: str,
        roles: Sequence[str] = ("approver",),
        comment: str = "",
        tenant: str | None = None,
    ) -> ApprovalRequest:
        """Reject a request, as the person ``by``. The call is not made."""
        return self._wait(self._decide("reject", approval_id, by, roles, comment, tenant), own=False)

    async def areject(
        self,
        approval_id: str,
        *,
        by: str,
        roles: Sequence[str] = ("approver",),
        comment: str = "",
        tenant: str | None = None,
    ) -> ApprovalRequest:
        """:meth:`reject` for async code."""
        return await self._await(self._decide("reject", approval_id, by, roles, comment, tenant), own=False)

    async def _decide(
        self, decision: str, approval_id: str, by: str, roles: Sequence[str], comment: str, tenant: str | None
    ) -> ApprovalRequest:
        session, plane = await self._ready()
        scope = Scope(
            tenant_id=tenant or self.scope.tenant_id,
            principal=Principal(id=by, kind="user", roles=tuple(roles)),
        )
        decide = plane.approvals.approve if decision == "approve" else plane.approvals.reject
        request = await decide(approval_id, scope=scope, comment=comment)
        if request.status is ApprovalStatus.PENDING or request.action not in self._registered:
            return request  # more people have to approve it, or another application makes it
        record = await plane.ledger.find(request.action_id)
        if record is None or record.mode != self.mode:
            return request  # shadow mode was turned on, or off, since it was asked for
        waiting = session.awaited.get(request.action_id)
        if waiting is not None:
            waiting.news.set()
        elif self._held_up(request.action):
            plane.make(request.action_id)  # as soon as the caller's event loop goes on
        else:
            try:
                await plane.resume(request.action_id)  # make the call, or close it, right away
            except Exception:
                log.exception("continuing action %s after its approval failed", request.action_id)
        return request

    def tick(self) -> dict[str, int]:
        """Run the housekeeping now: make approved calls, retry, and settle calls left in flight."""
        return self._wait(self._tick(), own=False)

    async def atick(self) -> dict[str, int]:
        """:meth:`tick` for async code."""
        return await self._await(self._tick(), own=False)

    async def _tick(self) -> dict[str, int]:
        _, plane = await self._ready()
        return await plane.tick()

    def run(self, fn: Callable[[ActionPlane], Awaitable[T]]) -> T:
        """Call ``fn`` with the action plane on the loop of SafeActions, and return what it returns.

        The plane and its database belong to that loop. Use this for what has no method
        here, for example a kill switch:
        ``safe.run(lambda plane: plane.controls.engage("global", reason="incident"))``.
        """

        async def call() -> T:
            _, plane = await self._ready()
            return await fn(plane)

        return self._wait(call(), own=False)

    async def arun(self, fn: Callable[[ActionPlane], Awaitable[T]]) -> T:
        """:meth:`run` for async code."""

        async def call() -> T:
            _, plane = await self._ready()
            return await fn(plane)

        return await self._await(call(), own=False)

    # -- closing ----------------------------------------------------------------------------------

    def close(self, *, timeout: float = 30.0) -> None:
        """Stop the housekeeping and close the database. Calls after this raise an error.

        Calls that are being made get ``timeout`` seconds to end, so that what they did is
        recorded. What became of one that takes longer is found out later, as after a crash.
        Async code uses :meth:`aclose`: an async function cannot go on while its event loop
        waits here.
        """
        with self._lock:
            if self._closed:
                return
            self._closed = True
            session = self._session
        _ALL.discard(self)
        if session is None:
            return
        worker = session.worker
        if worker.thread is threading.current_thread():
            # Code on the loop of SafeActions closes it. It cannot wait for itself.
            ending = worker.loop.create_task(session.end(0.0))
            ending.add_done_callback(lambda _: worker.stop(0.0))
            return
        with contextlib.suppress(RuntimeError):
            asyncio.get_running_loop()  # its async functions stand still meanwhile
            timeout = min(timeout, 3.0)
        try:
            asyncio.run_coroutine_threadsafe(session.end(timeout), worker.loop).result(timeout + 30.0)
        except Exception:
            log.exception("closing SafeActions %r failed", self.name)
        self._runner.close(5.0)
        worker.stop(30.0)

    async def aclose(self, *, timeout: float = 30.0) -> None:
        """:meth:`close` for async code."""
        await asyncio.to_thread(self.close, timeout=timeout)

    def _forked(self) -> None:
        """Start over in a forked process, where the threads and connections of the parent do not exist."""
        _LEFT_BEHIND.append((self._session, self._runner.forget()))
        self._lock = threading.Lock()
        for entry in self._registered.values():
            entry.maker.home.forget()
        if self._session is not None:
            self._session = None
            self._lost_database = isinstance(self._database, Database)

    def __enter__(self) -> SafeActions:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    async def __aenter__(self) -> SafeActions:
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.aclose()

    def __repr__(self) -> str:
        return f"<SafeActions {self.name} ({len(self._registered)} tools)>"


def _did_not_run(record: ActionRecord) -> bool:
    """Whether a call was certainly not made, so that asking again is a new request."""
    if record.state in _DID_NOT_RUN:
        return True
    # A person looked at a call whose outcome was unknown and found that it was not made.
    resolution = record.resolution
    return (
        record.state is ActionState.NEEDS_HUMAN and resolution is not None and not resolution.get("applied")
    )


def _found_out(record: ActionRecord, result: ActionResult) -> ActionResult:
    """The result of a call whose outcome was unknown, once a person has said what became of it."""
    resolution = record.resolution
    if result.status is not ActionStatus.NEEDS_HUMAN or resolution is None:
        return result
    made = bool(resolution.get("applied"))
    who = str(resolution.get("by") or "a person").removeprefix("user:")
    note = str(resolution.get("note") or "")
    found = f"{who} found that the call was {'made' if made else 'not made'}" + (f": {note}" if note else "")
    status = ActionStatus.SUCCEEDED if made else ActionStatus.FAILED
    return result.model_copy(update={"status": status, "reasons": [found]})


def _made_before(record: ActionRecord, result: ActionResult, arguments: Mapping[str, Any]) -> ActionResult:
    """The answer to a call that is not made: its ``key`` names a request that was made with other arguments.

    It must not pass for that request, whose amount or recipient may be another, so it is ``invalid``
    and says in words what became of the one before.
    """
    answered = result.status is ActionStatus.SUCCEEDED and result.receipt is not None
    return ActionResult(
        action_id=record.action_id,
        action=record.action,
        status=ActionStatus.INVALID,
        reasons=[
            f"{_MADE_BEFORE} ({_difference(record.proposal.params, arguments)}), and it is made once",
            f"{'that call answered' if answered else 'about that call'}: {describe(result)}",
        ],
    )


def _is_langchain_tool(target: Any) -> bool:
    """A LangChain tool, told without importing LangChain."""
    return any(
        cls.__name__ == "BaseTool" and cls.__module__.startswith("langchain_core.tools")
        for cls in type(target).__mro__
    )


class SafeFunction:
    """A function whose calls go through the action plane. :meth:`SafeActions.tool` makes them.

    Call it as you would the function. It returns an
    :class:`~honeyguide.core.ActionResult`: ``status`` says whether the call was made,
    waits for a person (``approval_id``) or was refused (``reasons``), and ``output`` holds
    what the function returned, as JSON. A wrapped async function gives a coroutine.
    """

    def __init__(
        self,
        safe: SafeActions,
        fn: Callable[..., Any],
        *,
        name: str | None,
        description: str | None,
        risk: RiskClass | str | int,
        key: Callable[[dict[str, Any]], str] | None,
        key_argument: str | None,
        lookup: Lookup | None,
        approvers: Sequence[str],
        approval_timeout: float | None,
    ) -> None:
        _refuse_what_cannot_be_called(fn)
        functools.update_wrapper(self, fn)
        self.safe = safe
        """The SafeActions this function belongs to."""
        self.fn = fn
        """The function itself. Calling it directly bypasses the action plane."""
        tool = self._tool = Tool(fn)
        self._is_async = inspect.iscoroutinefunction(fn) or inspect.iscoroutinefunction(type(fn).__call__)
        if self._is_async and hasattr(inspect, "markcoroutinefunction"):
            inspect.markcoroutinefunction(self)
        schema = tool.spec().parameters
        if key_argument is not None:
            if key_argument not in schema["properties"]:
                raise ConfigurationError(f"{tool.name} has no argument {key_argument!r} for the key")
            schema = without(schema, key_argument)
        # Callers leave the key out: Honeyguide fills it in when it makes the call. And what
        # `**kwargs` would take has no name to show to a model or to a person who approves.
        signature = inspect.signature(fn)
        self._signature = signature.replace(
            parameters=[
                parameter
                for parameter in signature.parameters.values()
                if parameter.name != key_argument
                and parameter.kind not in (parameter.VAR_POSITIONAL, parameter.VAR_KEYWORD)
            ]
        )
        self.parameters: dict[str, Any] = schema
        """The JSON Schema of the arguments a caller gives."""
        self.description = (description or tool.description).strip()
        """The description, from the docstring unless given."""
        self._key_argument = key_argument

        def read(arguments: dict[str, Any], idempotency_key: str | None) -> BaseModel:
            values = dict(arguments)
            if key_argument is not None:
                values[key_argument] = idempotency_key
            return tool.params_model.model_validate(values)

        def bound(arguments: dict[str, Any], idempotency_key: str | None) -> Callable[[], Any]:
            try:
                validated = read(with_bytes(arguments), idempotency_key)
            except Exception as exc:
                raise PermanentError(f"invalid arguments: {'; '.join(_complaints(exc))}") from exc
            positional, by_name = tool.call_arguments(validated)
            return functools.partial(fn, *positional, **by_name)

        async def awaited(arguments: dict[str, Any], idempotency_key: str | None) -> Any:
            return await bound(arguments, idempotency_key)()

        def plain(arguments: dict[str, Any], idempotency_key: str | None) -> Any:
            return bound(arguments, idempotency_key)()

        self._entry = safe._register(
            origin=fn,
            operation=tool.name,
            description=self.description,
            input_schema=schema,
            check=argument_check(schema, lambda values: read(values, EXAMPLE_KEY)),
            calls=Calls(awaited=awaited) if self._is_async else Calls(plain=plain),
            name=name,
            risk=risk,
            key=key,
            passes_key=key_argument is not None,
            lookup=lookup,
            approvers=approvers,
            approval_timeout=approval_timeout,
        )
        self.action = self._entry.action
        """The name of the action, as approvals and the ledger show it."""

    def _arguments(self, args: tuple[Any, ...], kwargs: dict[str, Any]) -> dict[str, Any]:
        self._no_key(kwargs)
        if self._tool._single_model:
            # The function takes one pydantic model: give it the model, or the model's fields.
            (name,) = self._signature.parameters
            given = args[0] if len(args) == 1 and not kwargs else kwargs.get(name) if not args else None
            if isinstance(given, BaseModel):
                values = given.model_dump(by_alias=True)
                if self._key_argument is not None and self._key_argument not in given.model_fields_set:
                    values.pop(self._key_argument, None)
                return values
            if not args and not isinstance(given, Mapping):
                return dict(kwargs)
        try:
            bound = self._signature.bind(*args, **kwargs)
        except TypeError as exc:
            raise ValidationFailedError(f"invalid arguments for {self.action}: {exc}") from exc
        if self._tool._single_model:
            (model,) = bound.arguments.values()
            if not isinstance(model, Mapping):
                raise ValidationFailedError(f"{self.action} takes a {self._tool.params_model.__name__}")
            return dict(model)
        return dict(bound.arguments)

    def _no_key(self, arguments: Mapping[str, Any]) -> None:
        if self._key_argument is not None and self._key_argument in arguments:
            raise ValidationFailedError(f"{self._key_argument!r} is filled in by Honeyguide; do not pass it")

    def __call__(self, *args: Any, **kwargs: Any) -> Any:
        """Call the function through the action plane; a coroutine when the function is async."""
        arguments = self._arguments(args, kwargs)
        if self._is_async:
            return self.ainvoke(arguments)
        return self.invoke(arguments)

    def invoke(
        self,
        arguments: Mapping[str, Any],
        *,
        scope: Scope | None = None,
        thread: str | None = None,
        provenance: Provenance | None = None,
    ) -> ActionResult:
        """Call with ``arguments`` as a mapping, and say for whom (``scope``) and in which
        conversation (``thread``): the same arguments in the same thread are one request."""
        self._no_key(arguments)
        return self.safe._propose_sync(
            self._entry, arguments, scope=scope or self.safe.scope, thread=thread, provenance=provenance
        )

    async def ainvoke(
        self,
        arguments: Mapping[str, Any],
        *,
        scope: Scope | None = None,
        thread: str | None = None,
        provenance: Provenance | None = None,
    ) -> ActionResult:
        """:meth:`invoke` for async code."""
        self._no_key(arguments)
        return await self.safe._propose_async(
            self._entry, arguments, scope=scope or self.safe.scope, thread=thread, provenance=provenance
        )

    def __repr__(self) -> str:
        return f"<safe function {self.action}>"


EXAMPLE_KEY = stable_id("act", "example")
"""Stands in for the idempotency key while arguments are checked: it looks like one."""


def _refuse_what_cannot_be_called(fn: Callable[..., Any]) -> None:
    """Say at once what would fail with the first call, or later, after a person has approved it."""
    name = getattr(fn, "__qualname__", None) or repr(fn)
    if isinstance(fn, SafeFunction):
        raise ConfigurationError(f"{fn.action} is a safe tool already")
    if inspect.isgeneratorfunction(fn) or inspect.isasyncgenfunction(fn):
        raise ConfigurationError(
            f"{name} is a generator: calling it does nothing yet. Wrap a function that does its work and returns"
        )
    if isinstance(fn, type):
        raise ConfigurationError(f"{name} is a class; SafeActions.tool wraps a function or a tool")
    try:
        parameters = list(inspect.signature(fn).parameters.values())
    except (TypeError, ValueError) as exc:
        raise ConfigurationError(f"the arguments of {name} cannot be told: {exc}") from exc
    if parameters and parameters[0].name in ("self", "cls") and inspect.isfunction(fn):
        raise ConfigurationError(
            f"{name} is a method, and in the class body it has no object yet. "
            "Wrap the method of an object: safe.tool(payments.refund)"
        )
    if any(parameter.kind is parameter.POSITIONAL_ONLY for parameter in parameters):
        raise ConfigurationError(f"{name} takes arguments by position only; a call names its arguments")
    if parameters and all(p.kind in (p.VAR_POSITIONAL, p.VAR_KEYWORD) for p in parameters):
        raise ConfigurationError(
            f"{name} takes *args or **kwargs only, so nobody can be told what a call gives it. Name the arguments "
            "(a decorator keeps the names of the function it wraps with functools.wraps)"
        )


def without(schema: dict[str, Any], argument: str) -> dict[str, Any]:
    """A JSON Schema of arguments without one of them."""
    trimmed = dict(schema)
    trimmed["properties"] = {
        name: value for name, value in schema.get("properties", {}).items() if name != argument
    }
    if "required" in schema:
        trimmed["required"] = [name for name in schema["required"] if name != argument]
        if not trimmed["required"]:
            del trimmed["required"]
    return trimmed
