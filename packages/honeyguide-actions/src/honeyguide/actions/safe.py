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
"""

from __future__ import annotations

import asyncio
import atexit
import contextlib
import contextvars
import functools
import inspect
import json
import logging
import threading
import weakref
from collections.abc import Awaitable, Callable, Coroutine, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal, TypeVar, overload

from pydantic import BaseModel, RootModel

from honeyguide.core.actions import ActionDescription, ActionResult, ActionStatus, RiskClass
from honeyguide.core.canonical import content_hash, to_jsonable
from honeyguide.core.clock import Clock, SystemClock
from honeyguide.core.connectors import ConnectorCapabilities, ObjectSpec, Record, WriteReceipt
from honeyguide.core.db import Database, connect, default_database_url
from honeyguide.core.errors import (
    ConfigurationError,
    HoneyguideError,
    PermanentError,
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
from .ledger import ActionRecord, ActionState
from .plane import ActionPlane, PlaneSettings
from .policy import PolicyEngine
from .registry import ActionRegistry, ActionSpec, Write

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

# The event loop of the code that called, while SafeActions makes the call for it. An async
# function then runs on that loop, where the clients it shares with the rest of the
# application live, and not on the loop of SafeActions.
_CALLER_LOOP: contextvars.ContextVar[asyncio.AbstractEventLoop | None] = contextvars.ContextVar(
    "honeyguide_safe_caller_loop", default=None
)

_OPEN: weakref.WeakSet[SafeActions] = weakref.WeakSet()


@atexit.register
def _close_all() -> None:  # pragma: no cover - runs when the interpreter exits
    for safe in list(_OPEN):
        try:
            safe.close()
        except Exception:
            log.exception("closing %r failed", safe)


def describe(result: ActionResult) -> str:
    """What a model is told about a call: the function's answer, or where the call stands.

    The answer of a call that was made comes back as it is (JSON for anything but text).
    Every other outcome is one sentence that says what happened and names the action, so
    that a model can tell the person it works for, and ask again with the same arguments
    to learn how a waiting call ended.
    """
    status = result.status
    ids = f"action {result.action_id}"
    if status is ActionStatus.SUCCEEDED:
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
        return (
            f"Not done yet: this call could not be made now, and is tried again later ({ids}). "
            "Ask again with the same arguments to see how it ended."
        )
    if status is ActionStatus.NEEDS_HUMAN:
        return (
            f"Unknown outcome: the call may or may not have been made, and a person has to find out ({ids})."
        )
    reasons = "; ".join(result.reasons)
    ended = _ENDED.get(status, f"was {status.value}")
    return f"Not done: the call {ended}" + (f": {reasons}" if reasons else "") + f" ({ids})."


_ENDED = {ActionStatus.FAILED: "failed", ActionStatus.EXPIRED: "expired", ActionStatus.CONFLICT: "conflicted"}


class _Arguments(RootModel[dict[str, Any]]):
    """A call's arguments, already checked against the tool's own JSON Schema."""


def _plan_call(params: BaseModel) -> Write:
    return Write.call(params.model_dump(mode="json"))


@dataclass
class _FunctionSpec(ActionSpec):
    """An action that makes one call of a wrapped function.

    The model sees the function's own description and argument schema, and the plane
    checks the arguments against that schema.
    """

    input_schema: dict[str, Any] | None = None

    def describe(self) -> ActionDescription:
        return ActionDescription(
            name=self.name,
            description=self.description,
            parameters=dict(self.input_schema or {}),
            risk=self.risk,
        )

    def validate_params(self, params: Mapping[str, Any]) -> tuple[BaseModel | None, list[str]]:
        values = dict(params)
        errors = schema_errors(values, self.input_schema or {"type": "object"})
        if errors:
            return None, errors
        return _Arguments(values), []


Make = Callable[[dict[str, Any], "str | None"], Awaitable[Any]]
"""Makes one call: takes the arguments and the idempotency key, and returns the answer as JSON."""

Lookup = Callable[[str, dict[str, Any]], Any]
"""Finds out after a crash whether a call was made: takes the idempotency key and the
arguments, and returns the answer of the call that was made, or ``None`` when none was."""


class _CallMaker:
    """The connector that makes the calls of one wrapped function for the action plane.

    One connector per function, so that each says for itself whether its target takes an
    idempotency key and can be asked about a call.
    """

    def __init__(
        self, name: str, operation: str, make: Make, *, passes_key: bool, lookup: Lookup | None
    ) -> None:
        self.name = name
        self.operation = operation
        self._make = make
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
        try:
            output = await self._make(dict(arguments), idempotency_key)
        except HoneyguideError:
            raise
        except Exception as exc:
            # The function may have done its work before it raised.
            raise UncertainOutcomeError(
                f"{operation} raised {type(exc).__name__}: {str(exc)[:300]}; it may or may not have been made"
            ) from exc
        return WriteReceipt(object_type=operation, id="", version="", output=_as_json(output))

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
        lookup = self._lookup
        found = (
            await lookup(key, arguments)
            if inspect.iscoroutinefunction(lookup)
            else await asyncio.to_thread(lookup, key, arguments)
        )
        if inspect.isawaitable(found):
            found = await found
        if found is None:
            return None
        return WriteReceipt(
            object_type=self.operation, id="", version="", idempotent_replay=True, output=_as_json(found)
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


def _as_json(value: Any) -> Any:
    """A call's answer as JSON. The call was made: an answer without a JSON form is kept as text."""
    try:
        return to_jsonable(value)
    except (TypeError, ValueError):
        return to_jsonable(str(value))


def _did_not_run(record: ActionRecord) -> bool:
    """Whether a call was certainly not made, so that asking again is a new request."""
    if record.state in _DID_NOT_RUN:
        return True
    # A person looked at a call whose outcome was unknown and found that it was not made.
    resolution = record.resolution
    return (
        record.state is ActionState.NEEDS_HUMAN and resolution is not None and not resolution.get("applied")
    )


def _answers(record: ActionRecord, *, call: str | None, recent: bool) -> bool:
    """Whether an earlier action is the answer to a call, so that the call does not start another.

    * The same tool call, which an agent framework runs again after an interrupt or a
      crash, gets its own action back, however that ended.
    * Another call with the same arguments gets an action that is still open or was made,
      and a call that a person rejected: their "no" stands, and the agent learns of it.
    * A call that was not made for any other reason (refused by policy, failed, expired)
      is asked anew.
    """
    if call is not None and record.origin.visit == call:
        return True
    return recent and (not _did_not_run(record) or record.state is ActionState.REJECTED)


def _same_definition(old: Any, new: Any) -> bool:
    """Whether ``new`` is ``old`` defined again, as when a notebook cell runs a second time."""
    if old is new:
        return True
    if callable(old) and callable(new) and type(old) is type(new):
        same_code = getattr(old, "__module__", None) == getattr(new, "__module__", None) and getattr(
            old, "__qualname__", object()
        ) == getattr(new, "__qualname__", object())
        if same_code:
            return True
    return type(old) is type(new) and getattr(old, "name", object()) == getattr(new, "name", object())


async def run_where_called(coro: Coroutine[Any, Any, T]) -> T:
    """Run ``coro`` on the event loop of the code that made the call, when there is one.

    An async function may use clients that belong to the application's event loop, such as
    a shared HTTP client. While a caller waits for its call, its loop is free, so the
    function runs there. A call the housekeeping makes later, after an approval, has no
    caller and runs on the loop of :class:`SafeActions`.
    """
    caller = _CALLER_LOOP.get()
    if (
        caller is None
        or caller.is_closed()
        or not caller.is_running()
        or caller is asyncio.get_running_loop()
    ):
        return await coro
    return await asyncio.wrap_future(asyncio.run_coroutine_threadsafe(coro, caller))


@dataclass(frozen=True)
class _Registered:
    """What SafeActions keeps about one wrapped function or tool."""

    action: str
    operation: str
    origin: Any
    maker: _CallMaker
    key: Callable[[dict[str, Any]], str] | None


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
    * ``name``: the first part of each action's name, ``<name>.<function>``.
    * ``scope``: whom calls act for: tenant ``default`` and the agent principal ``agent``
      by default. ``scope_from`` picks the scope per call from what the framework passes
      along (for LangChain tools, the ``RunnableConfig``); returning ``None`` keeps
      ``scope``.
    * ``trust``: how far the text that steered the agent can be trusted. By default an
      agent may have read text from outside, such as a customer's message, so the default
      policy asks a person before a medium-risk call too. Say ``"user"`` when only your
      own people talk to the agent.
    * ``policy`` and ``settings``: the action plane's. The default policy asks a person
      before every high-risk call; ``risk`` is set per function, high by default.
    * ``mode``: ``"shadow"`` records what each call would do and makes none.
    * ``wait``: how many seconds a call waits for its outcome, such as a person's decision
      or another try, before it answers that it is waiting. ``poll_interval`` is how often
      it looks for a decision.
    * ``repeat_window``: outside a conversation, the same call with the same arguments
      within this many seconds is the same request. Within a conversation (a LangGraph
      thread, or ``thread=``), it is the same request for as long as the thread lasts.
    * ``sweep_interval``: how often the housekeeping runs, in seconds: it makes approved
      calls, retries and settles calls a crash left in flight. ``None`` turns it off, so
      that calls are made only while their caller waits (call :meth:`tick` yourself).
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
        self._settings = settings
        self._ledger_chain = ledger_chain
        self._registry = ActionRegistry()
        self._registered: dict[str, _Registered] = {}
        self._lock = threading.Lock()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread: threading.Thread | None = None
        self._closed = False
        self._plane: ActionPlane | None = None
        self._db: Database | None = None
        self._opening: asyncio.Lock | None = None
        self._sweeper: asyncio.Task[None] | None = None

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

        * ``name``: the action's name; ``<SafeActions name>.<function name>`` by default.
        * ``risk``: what policy sees; high by default, so the default policy asks a person.
        * ``key``: names the request: takes the arguments and returns a string, and calls
          with the same string are one action, whatever else differs. For example
          ``key=lambda a: f"refund:{a['order_id']}"`` allows one refund per order. Without
          it, the same arguments in the same conversation, or within ``repeat_window``
          seconds, are one action.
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
        make: Make,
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
            raise ConfigurationError(f"action name {action!r} must be letters, digits, '_', '-' and '.'")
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
        )
        maker = _CallMaker(action, operation, make, passes_key=passes_key, lookup=lookup)
        entry = _Registered(action=action, operation=operation, origin=origin, maker=maker, key=key)
        with self._lock:
            if self._closed:
                raise ConfigurationError(f"SafeActions {self.name!r} is closed")
            existing = self._registered.get(action)
            if existing is not None:
                if not _same_definition(existing.origin, origin):
                    raise ConfigurationError(
                        f"{action!r} is already a safe tool of SafeActions {self.name!r}: give the new one a name"
                    )
                # The same function defined again replaces the old one.
                self._registry.remove(action)
            self._registry.add(spec)
            self._registered[action] = entry
            plane = self._plane
            if plane is not None:
                plane.connectors[action] = maker
                maker.ledger = plane.ledger
        return entry

    # -- the event loop -------------------------------------------------------------------------

    def _start(self) -> asyncio.AbstractEventLoop:
        with self._lock:
            if self._closed:
                raise ConfigurationError(f"SafeActions {self.name!r} is closed")
            if self._loop is None:
                loop = asyncio.new_event_loop()
                started = threading.Event()
                thread = threading.Thread(
                    target=self._serve,
                    args=(loop, started),
                    name=f"honeyguide-safe-actions:{self.name}",
                    daemon=True,
                )
                thread.start()
                started.wait()
                self._loop, self._thread = loop, thread
                _OPEN.add(self)
            return self._loop

    @staticmethod
    def _serve(loop: asyncio.AbstractEventLoop, started: threading.Event) -> None:
        asyncio.set_event_loop(loop)
        loop.call_soon(started.set)
        try:
            loop.run_forever()
        finally:
            leftover = asyncio.all_tasks(loop)
            for task in leftover:
                task.cancel()
            loop.run_until_complete(asyncio.gather(*leftover, return_exceptions=True))
            loop.run_until_complete(loop.shutdown_asyncgens())
            loop.run_until_complete(loop.shutdown_default_executor())
            loop.close()

    def _wait(self, coro: Coroutine[Any, Any, T]) -> T:
        """Run ``coro`` on the loop of SafeActions and wait for it in this thread."""
        try:
            loop = self._start()
        except BaseException:
            coro.close()
            raise
        try:
            running: asyncio.AbstractEventLoop | None = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        if running is loop:
            coro.close()
            raise RuntimeError(
                "a SafeActions call cannot wait on SafeActions' own event loop; use the async method"
            )
        return asyncio.run_coroutine_threadsafe(coro, loop).result()

    async def _await(self, coro: Coroutine[Any, Any, T]) -> T:
        """Run ``coro`` on the loop of SafeActions, and await it on the caller's loop.

        The work goes on if the caller is cancelled, so that a call is never cut off between
        being sent and being recorded.
        """
        try:
            loop = self._start()
        except BaseException:
            coro.close()
            raise
        running = asyncio.get_running_loop()
        if running is loop:
            return await coro
        token = _CALLER_LOOP.set(running)
        try:
            future = asyncio.run_coroutine_threadsafe(coro, loop)
        finally:
            _CALLER_LOOP.reset(token)
        return await asyncio.shield(asyncio.wrap_future(future))

    async def _ready(self) -> ActionPlane:
        """The action plane, opened on first use."""
        plane = self._plane
        if plane is not None:
            return plane
        if self._opening is None:
            self._opening = asyncio.Lock()
        async with self._opening:
            # Another call may have opened it while this one waited for the lock.
            return self._plane or await self._open()

    async def _open(self) -> ActionPlane:
        """Open the database and set the action plane up on it."""
        given = self._database
        db = given if isinstance(given, Database) else connect(given or default_database_url())
        await db.open()
        try:
            with self._lock:
                makers = {entry.action: entry.maker for entry in self._registered.values()}
                plane = ActionPlane(
                    db,
                    registry=self._registry,
                    connectors=makers,
                    policy=self._policy,
                    settings=self._settings,
                    clock=self.clock,
                    ledger_chain=self._ledger_chain,
                )
                for maker in makers.values():
                    maker.ledger = plane.ledger
            if self._migrate if self._migrate is not None else db.dialect == "sqlite":
                await plane.migrate()
        except BaseException:
            await db.close()
            raise
        with self._lock:
            # Tools wrapped while the plane was being set up.
            for entry in self._registered.values():
                if entry.action not in plane.connectors:
                    plane.connectors[entry.action] = entry.maker
                    entry.maker.ledger = plane.ledger
            self._db = db
            self._plane = plane
        if self.sweep_interval is not None:
            self._sweeper = asyncio.get_running_loop().create_task(
                self._sweep(plane, self.sweep_interval), name=f"honeyguide-safe-actions:{self.name}:sweep"
            )
        return plane

    async def _sweep(self, plane: ActionPlane, interval: float) -> None:
        while True:
            await asyncio.sleep(interval)
            try:
                await plane.tick()
            except Exception:
                log.exception("the housekeeping of SafeActions %r failed", self.name)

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

    async def _key(
        self,
        plane: ActionPlane,
        entry: _Registered,
        scope: Scope,
        arguments: dict[str, Any],
        thread: str | None,
        call: str | None,
    ) -> str:
        """The idempotency key of a call: the same request is the same action."""
        if entry.key is not None:
            named = entry.key(dict(arguments))
            if not isinstance(named, str) or not named:
                raise ConfigurationError(f"the key of {entry.action!r} must return a string, not {named!r}")
            return "safe:" + content_hash({"action": entry.action, "key": named})
        intent = content_hash(
            {"principal": scope.principal.id, "action": entry.action, "arguments": to_jsonable(arguments)}
        )
        now = self.clock.now()
        if thread is not None:
            bases = [f"safe:{intent}:thread:{content_hash(thread)}"]
        else:
            period = int(now // self.repeat_window)
            # A call made just before the period changed still counts, so look one period back.
            bases = [f"safe:{intent}:{period - 1}", f"safe:{intent}:{period}"]
        free = 0
        for base in bases:
            number = 0
            while True:
                key = f"{base}:{number}"
                record: ActionRecord | None = await plane.ledger.find(stable_id("act", scope.tenant_id, key))
                if record is None:
                    break
                recent = thread is not None or record.created_at > now - self.repeat_window
                if _answers(record, call=call, recent=recent):
                    return key
                number += 1
            free = number
        return f"{bases[-1]}:{free}"

    async def _propose(
        self,
        entry: _Registered,
        arguments: dict[str, Any],
        *,
        scope: Scope,
        thread: str | None,
        provenance: Provenance | None,
        call: str | None = None,
    ) -> ActionResult:
        """Propose one call, and wait for its approval as long as ``wait`` allows.

        ``call`` is the id an agent framework gives the tool call, when it gives one.
        """
        plane = await self._ready()
        key = await self._key(plane, entry, scope, arguments, thread, call)
        result = await plane.propose(
            entry.action,
            arguments,
            scope=scope,
            idempotency_key=key,
            rationale=f"{scope.principal.id} called {entry.operation}",
            provenance=provenance if provenance is not None else self._provenance(scope),
            mode=self.mode,
            workflow=f"safe-actions:{self.name}",
            node=entry.operation,
            visit=call,
        )
        deadline = self.clock.now() + self.wait
        while not result.terminal and self.clock.now() < deadline:
            now = self.clock.now()
            pause = self.poll_interval
            if result.status is ActionStatus.PENDING_RETRY and result.retry_after is not None:
                # Another try, or a claim of a process that may have died: wait until it is due.
                pause = max(result.retry_after - now, 0.05)
            await self.clock.sleep(min(pause, deadline - now))
            result = await plane.resume(result.action_id)
        return result

    def _propose_sync(
        self,
        entry: _Registered,
        arguments: dict[str, Any],
        *,
        scope: Scope,
        thread: str | None = None,
        provenance: Provenance | None = None,
        call: str | None = None,
    ) -> ActionResult:
        return self._wait(
            self._propose(entry, arguments, scope=scope, thread=thread, provenance=provenance, call=call)
        )

    async def _propose_async(
        self,
        entry: _Registered,
        arguments: dict[str, Any],
        *,
        scope: Scope,
        thread: str | None = None,
        provenance: Provenance | None = None,
        call: str | None = None,
    ) -> ActionResult:
        return await self._await(
            self._propose(entry, arguments, scope=scope, thread=thread, provenance=provenance, call=call)
        )

    # -- what a person decides ----------------------------------------------------------------------

    def pending(self, *, tenant: str | None = None) -> list[ApprovalRequest]:
        """The approval requests that wait for a person, oldest first, for this tenant or ``tenant``."""
        return self._wait(self._pending(tenant))

    async def _pending(self, tenant: str | None) -> list[ApprovalRequest]:
        plane = await self._ready()
        return await plane.approvals.list_requests(
            tenant_id=tenant or self.scope.tenant_id, status=ApprovalStatus.PENDING.value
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

        ``honeyguide approvals approve``, the approvals page and Slack decide the same
        requests; after them, the housekeeping makes the call within ``sweep_interval``.
        """
        return self._wait(self._decide("approve", approval_id, by, roles, comment, tenant))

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
        return self._wait(self._decide("reject", approval_id, by, roles, comment, tenant))

    async def _decide(
        self, decision: str, approval_id: str, by: str, roles: Sequence[str], comment: str, tenant: str | None
    ) -> ApprovalRequest:
        plane = await self._ready()
        scope = Scope(
            tenant_id=tenant or self.scope.tenant_id,
            principal=Principal(id=by, kind="user", roles=tuple(roles)),
        )
        decide = plane.approvals.approve if decision == "approve" else plane.approvals.reject
        request = await decide(approval_id, scope=scope, comment=comment)
        if request.status is not ApprovalStatus.PENDING and self._registry.find(request.action) is not None:
            try:
                await plane.resume(request.action_id)  # make the call, or close it, right away
            except Exception:
                log.exception("continuing action %s after its approval failed", request.action_id)
        return request

    def tick(self) -> dict[str, int]:
        """Run the housekeeping now: make approved calls, retry, and settle calls left in flight."""
        return self._wait(self._tick())

    async def _tick(self) -> dict[str, int]:
        plane = await self._ready()
        return await plane.tick()

    def run(self, fn: Callable[[ActionPlane], Awaitable[T]]) -> T:
        """Call ``fn`` with the action plane on the loop of SafeActions, and return what it returns.

        The plane and its database belong to that loop. Use this for what has no method
        here, for example a kill switch:
        ``safe.run(lambda plane: plane.controls.engage("global", reason="incident"))``.
        """

        async def call() -> T:
            return await fn(await self._ready())

        return self._wait(call())

    async def arun(self, fn: Callable[[ActionPlane], Awaitable[T]]) -> T:
        """:meth:`run` for async code."""

        async def call() -> T:
            return await fn(await self._ready())

        return await self._await(call())

    # -- closing ----------------------------------------------------------------------------------

    def close(self) -> None:
        """Stop the housekeeping and close the database. Calls after this raise an error."""
        with self._lock:
            if self._closed:
                return
            self._closed = True
            loop, thread = self._loop, self._thread
        _OPEN.discard(self)
        if loop is None or thread is None:
            return
        if thread is threading.current_thread():
            loop.call_soon(loop.create_task, self._shutdown(stop=True))
            return
        try:
            asyncio.run_coroutine_threadsafe(self._shutdown(stop=False), loop).result(timeout=30)
        except Exception:
            log.exception("closing SafeActions %r failed", self.name)
        loop.call_soon_threadsafe(loop.stop)
        thread.join(timeout=30)

    async def aclose(self) -> None:
        """:meth:`close` for async code."""
        await asyncio.to_thread(self.close)

    async def _shutdown(self, *, stop: bool) -> None:
        sweeper, self._sweeper = self._sweeper, None
        if sweeper is not None:
            sweeper.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await sweeper
        db, self._db = self._db, None
        self._plane = None
        if db is not None:
            await db.close()
        if stop:
            asyncio.get_running_loop().stop()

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
        functools.update_wrapper(self, fn)
        self.safe = safe
        """The SafeActions this function belongs to."""
        self.fn = fn
        """The function itself. Calling it directly bypasses the action plane."""
        self._tool = Tool(fn)
        self._signature = inspect.signature(fn)
        self._is_async = inspect.iscoroutinefunction(fn) or inspect.iscoroutinefunction(type(fn).__call__)
        schema = self._tool.spec().parameters
        if key_argument is not None:
            if key_argument not in self._signature.parameters:
                raise ConfigurationError(f"{self._tool.name} has no argument {key_argument!r} for the key")
            schema = _without(schema, key_argument)
            # Callers leave the key out: Honeyguide fills it in when it makes the call.
            self._signature = self._signature.replace(
                parameters=[p for p in self._signature.parameters.values() if p.name != key_argument]
            )
        self.parameters: dict[str, Any] = schema
        """The JSON Schema of the arguments a caller gives."""
        self.description = (description or self._tool.description).strip()
        """The description, from the docstring unless given."""
        self._key_argument = key_argument
        tool = self._tool

        async def make(arguments: dict[str, Any], idempotency_key: str | None) -> Any:
            values = dict(arguments)
            if key_argument is not None:
                values[key_argument] = idempotency_key
            try:
                validated = tool.validate_arguments(values)
            except ValidationFailedError as exc:
                raise PermanentError(str(exc)) from exc
            if self._is_async:
                return await run_where_called(tool.invoke(validated))
            return await tool.invoke(validated)

        self._entry = safe._register(
            origin=fn,
            operation=tool.name,
            description=self.description,
            input_schema=schema,
            make=make,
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
        if self._key_argument is not None and self._key_argument in kwargs:
            raise ValidationFailedError(f"{self._key_argument!r} is filled in by Honeyguide; do not pass it")
        try:
            bound = self._signature.bind(*args, **kwargs)
        except TypeError as exc:
            raise ValidationFailedError(f"invalid arguments for {self.action}: {exc}") from exc
        return to_jsonable(dict(bound.arguments))  # type: ignore[no-any-return]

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
        return self.safe._propose_sync(
            self._entry,
            to_jsonable(dict(arguments)),
            scope=scope or self.safe.scope,
            thread=thread,
            provenance=provenance,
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
        return await self.safe._propose_async(
            self._entry,
            to_jsonable(dict(arguments)),
            scope=scope or self.safe.scope,
            thread=thread,
            provenance=provenance,
        )

    def __repr__(self) -> str:
        return f"<safe function {self.action}>"


def _without(schema: dict[str, Any], argument: str) -> dict[str, Any]:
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
