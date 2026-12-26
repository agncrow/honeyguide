"""Test helpers.

* :class:`ScriptedModel`: a deterministic model gateway driven by a list of responses or a
  function. Use it wherever a test would otherwise call a real model.
* :class:`LocalContext`: an in-memory, non-durable context for unit-testing a single node
  or agent without the runtime.
* ``db``: a pytest fixture that yields a migrated-on-demand database, once for SQLite and
  once for Postgres when ``HONEYGUIDE_TEST_PG_DSN`` is set.
* :func:`crash_at` makes a named crash point raise :class:`SimulatedCrash` inside the
  running test, which stands in for the process dying at that exact point.

This module is a pytest plugin. Enable the fixtures with::

    pytest_plugins = ["honeyguide.core.testing"]
"""

from __future__ import annotations

import os
import random
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator, Mapping, Sequence
from typing import Any, ParamSpec, TypeVar, cast

from pydantic import BaseModel

from . import crashpoints
from .actions import (
    ActionDescription,
    ActionGateway,
    ActionOrigin,
    ActionProposal,
    ActionResult,
    ActionStatus,
)
from .budget import BudgetUsage
from .canonical import to_jsonable
from .clock import Clock, FakeClock
from .connectors import Connector, Record
from .context import Context, RunMode, TaintCell
from .db import Database, SqliteDatabase
from .errors import BudgetExceededError, CallFailedError, ConfigurationError, NotFoundError
from .handoff import Handoff
from .hooks import ModelHook, call_with_hooks, checked_hooks
from .ids import stable_id
from .llm import (
    CallContext,
    EmbeddingRequest,
    EmbeddingResponse,
    ModelDelta,
    ModelRequest,
    ModelResponse,
    TokenUsage,
    ToolCall,
)
from .memory import ContextBundle, ContextProvider, ContextQuery, MemoryWrite, MemoryWriteResult
from .provenance import Provenance
from .refs import ContextRef
from .scope import Scope
from .state import load_result
from .step import StepFunction
from .tools import Tool

__all__ = ["LocalContext", "ScriptedModel", "SimulatedCrash", "crash_at", "tool_call"]

P = ParamSpec("P")
R = TypeVar("R")
T = TypeVar("T")

ModelHandler = Callable[[ModelRequest], "ModelResponse | Awaitable[ModelResponse]"]


class SimulatedCrash(BaseException):
    """Raised at an armed crash point. Derives from ``BaseException`` so nothing handles it by accident."""


def crash_at(name: str, on_hit: int = 1) -> None:
    """Make the crash point ``name`` raise :class:`SimulatedCrash` the ``on_hit``-th time it is reached."""

    def boom(point: str) -> None:
        raise SimulatedCrash(point)

    crashpoints.arm(name, on_hit=on_hit, action=boom)


def tool_call(name: str, arguments: Mapping[str, Any] | None = None, *, id: str | None = None) -> ToolCall:
    """Shorthand for building a :class:`ToolCall` in a scripted response."""
    return ToolCall(id=id or f"call_{name}", name=name, arguments=dict(arguments or {}))


class ScriptedModel:
    """A model gateway that answers from a script.

    Pass a list of responses to be returned in order, or a function that maps a request to
    a response. Plain strings and dicts are accepted as shorthand: a string becomes the
    response text and a dict becomes the structured ``parsed`` output.

    Every request is recorded in :attr:`calls`.
    """

    def __init__(
        self,
        script: Sequence[ModelResponse | str | dict[str, Any]] | ModelHandler | None = None,
        *,
        model: str = "scripted-model",
        provider: str = "scripted",
        cost_per_call_usd: float = 0.0,
    ) -> None:
        self.model = model
        self.provider = provider
        self.cost_per_call_usd = cost_per_call_usd
        self.calls: list[ModelRequest] = []
        self._handler: ModelHandler | None = script if callable(script) else None
        self._queue: list[ModelResponse | str | dict[str, Any]] = (
            [] if callable(script) else list(script or [])
        )

    def push(self, *responses: ModelResponse | str | dict[str, Any]) -> None:
        self._queue.extend(responses)

    def _coerce(self, item: ModelResponse | str | dict[str, Any], request: ModelRequest) -> ModelResponse:
        if isinstance(item, ModelResponse):
            response = item
        elif isinstance(item, str):
            response = ModelResponse(content=item)
        else:
            import json

            response = ModelResponse(content=json.dumps(item, sort_keys=True), parsed=item)
        updates: dict[str, Any] = {}
        if not response.model:
            updates["model"] = request.model or self.model
        if not response.provider:
            updates["provider"] = self.provider
        if response.tool_calls and response.finish_reason == "stop":
            updates["finish_reason"] = "tool_calls"
        if response.usage.total == 0:
            text = "".join(m.text() for m in request.messages)
            updates["usage"] = TokenUsage(
                input_tokens=max(1, len(text) // 4), output_tokens=max(1, len(response.content) // 4)
            )
        if response.cost_usd == 0.0 and self.cost_per_call_usd:
            updates["cost_usd"] = self.cost_per_call_usd
        return response.model_copy(update=updates) if updates else response

    async def complete(
        self, request: ModelRequest, *, scope: Scope, context: CallContext | None = None
    ) -> ModelResponse:
        self.calls.append(request)
        if self._handler is not None:
            result = self._handler(request)
            if isinstance(result, Awaitable):
                result = await result
            return self._coerce(result, request)
        if not self._queue:
            raise ConfigurationError(
                f"ScriptedModel ran out of responses after {len(self.calls) - 1} calls "
                f"(task_type={request.task_type!r})"
            )
        return self._coerce(self._queue.pop(0), request)

    async def stream(
        self, request: ModelRequest, *, scope: Scope, context: CallContext | None = None
    ) -> AsyncIterator[ModelDelta]:
        response = await self.complete(request, scope=scope, context=context)
        if response.content:
            yield ModelDelta(content=response.content)
        yield ModelDelta(done=True, response=response, tool_calls=list(response.tool_calls))

    async def embed(
        self, request: EmbeddingRequest, *, scope: Scope, context: CallContext | None = None
    ) -> EmbeddingResponse:
        dims = request.dimensions or 8
        vectors = []
        for text in request.inputs:
            rng = random.Random(text)  # deterministic per input
            vectors.append([rng.uniform(-1, 1) for _ in range(dims)])
        return EmbeddingResponse(vectors=vectors, model=self.model, provider=self.provider)


class LocalContext(Context):
    """An in-memory context for unit tests. Effects run directly and nothing is durable.

    It keeps a list of every effect in :attr:`effects` so a test can assert on what a node did.
    """

    def __init__(
        self,
        *,
        scope: Scope | None = None,
        model: Any = None,
        actions: ActionGateway | Callable[[ActionProposal], ActionResult] | None = None,
        memory: ContextProvider | None = None,
        connectors: Mapping[str, Connector] | None = None,
        handoff: Handoff | None = None,
        clock: Clock | None = None,
        node: str = "node",
        workflow: str = "test",
        mode: RunMode = "live",
        taint: Provenance | None = None,
        signals: Mapping[str, Any] | None = None,
        model_hooks: Sequence[ModelHook] = (),
    ) -> None:
        self.run_id = "run_local"
        self.workflow = workflow
        self.workflow_version = "test"
        self.node = node
        self.visit_id = f"0.0:{node}"
        self.scope = scope or Scope.system("tenant-test")
        self.mode = mode
        self.handoff = handoff
        self._taint_cell = TaintCell(taint)
        self._model = model
        self._model_hooks = checked_hooks(model_hooks)
        self._actions = actions
        self._memory = memory
        self._connectors = dict(connectors or {})
        self._clock = clock or FakeClock()
        self._started = self._clock.now()
        self._signals = dict(signals or {})
        self._pins: dict[str, Any] = {}
        self._local_id = uuid.uuid4().hex[:12]
        self._counter = 0
        self._usage = BudgetUsage()
        self._rng = random.Random(0)  # deterministic for tests
        self.effects: list[tuple[str, str, Any]] = []
        self.events: list[tuple[str, dict[str, Any]]] = []
        self.proposals: list[ActionProposal] = []

    def _next(self) -> int:
        self._counter += 1
        return self._counter

    async def _run(self, name: str, call: Awaitable[T]) -> T:
        """Make a call. One that fails raises what it raises in a run: a ``CallFailedError``."""
        try:
            return await call
        except (BudgetExceededError, CallFailedError):
            raise
        except Exception as exc:
            details = getattr(exc, "details", None)
            raise CallFailedError(
                name,
                type(exc).__name__,
                str(exc) or type(exc).__name__,
                details=dict(details) if isinstance(details, Mapping) else None,
            ) from exc

    async def step(self, fn: StepFunction[P, R], /, *args: P.args, **kwargs: P.kwargs) -> R:
        self._next()
        result = await self._run(fn.name, fn.invoke(*args, **kwargs))
        output = to_jsonable(result)
        if fn.trust is not None:
            self.add_taint(Provenance.single(f"step:{fn.name}", fn.trust))
        self.effects.append(("step", fn.name, output))
        return cast(R, load_result(fn.result_adapter, output))

    async def model(self, request: ModelRequest) -> ModelResponse:
        if self._model is None:
            raise ConfigurationError("LocalContext has no model; pass model=ScriptedModel(...)")
        self._next()
        if not self._model_hooks:
            return await self._complete(request)
        response, effects = await call_with_hooks(self, request, self._model_hooks, self._complete)
        if effects:
            await self.emit("model.hooks", {"call": self._counter, "hooks": effects})
        return response

    async def _complete(self, request: ModelRequest) -> ModelResponse:
        assert self._model is not None
        context = CallContext(run_id=self.run_id, workflow=self.workflow, node=self.node)
        response: ModelResponse = await self._run(
            request.task_type, self._model.complete(request, scope=self.scope, context=context)
        )
        self._usage.model_calls += 1
        self._usage.tokens += response.usage.total
        self._usage.cost_usd += response.cost_usd
        self.effects.append(("model", request.task_type, response))
        return response

    async def tool(self, tool: Tool, arguments: Mapping[str, Any]) -> Any:
        self._next()
        validated = tool.validate_arguments(arguments)
        output = to_jsonable(await self._run(tool.name, tool.invoke(validated)))
        self._usage.tool_calls += 1
        self.add_taint(Provenance.single(f"tool:{tool.name}", tool.trust))
        self.effects.append(("tool", tool.name, output))
        return load_result(tool.result_adapter, output)

    async def propose(
        self,
        action: str,
        params: Mapping[str, Any] | BaseModel,
        *,
        rationale: str = "",
        evidence: Sequence[ContextRef] = (),
    ) -> ActionResult:
        seq = self._next()
        payload = params.model_dump(mode="json") if isinstance(params, BaseModel) else dict(params)
        proposal = ActionProposal(
            action=action,
            params=payload,
            rationale=rationale,
            evidence=tuple(evidence),
            provenance=self.taint,
            proposed_by=self.node,
        )
        self.proposals.append(proposal)
        action_id = stable_id("act", self.run_id, self.visit_id, str(seq))
        if self._actions is None:
            result = ActionResult(
                action_id=action_id, action=action, status=ActionStatus.SHADOWED, shadow=True
            )
        elif isinstance(self._actions, ActionGateway):
            result = await self._actions.submit(
                proposal,
                scope=self.scope,
                action_id=action_id,
                origin=ActionOrigin(
                    run_id=self.run_id, workflow=self.workflow, node=self.node, mode=self.mode
                ),
            )
        else:
            result = self._actions(proposal)
        self.effects.append(("action", action, result))
        return self._taint_with_output(action, result)

    def describe_action(self, action: str) -> ActionDescription:
        if isinstance(self._actions, ActionGateway):
            return self._actions.describe(action)
        return ActionDescription(name=action, parameters={"type": "object", "properties": {}})

    def _connector(self, name: str) -> Connector:
        try:
            return self._connectors[name]
        except KeyError:
            raise NotFoundError(f"no connector named {name!r}") from None

    async def lookup(
        self, connector: str, object_type: str, record_id: str, *, fields: Sequence[str] | None = None
    ) -> Record:
        self._next()
        conn = self._connector(connector)
        record = await self._run(
            f"{connector}:{object_type}", conn.read(self.scope, object_type, record_id, fields=fields)
        )
        self.add_taint(record.provenance(connector, conn.object_spec(object_type)))
        self.effects.append(("lookup", f"{connector}:{object_type}/{record_id}", record))
        return record

    async def query(
        self,
        connector: str,
        object_type: str,
        where: Mapping[str, Any],
        *,
        fields: Sequence[str] | None = None,
        limit: int = 50,
    ) -> list[Record]:
        self._next()
        conn = self._connector(connector)
        records = await self._run(
            f"{connector}:{object_type}",
            conn.query(self.scope, object_type, where, fields=fields, limit=limit),
        )
        for record in records:
            self.add_taint(record.provenance(connector, conn.object_spec(object_type)))
        self.effects.append(("query", f"{connector}:{object_type}", records))
        return records

    async def retrieve(self, query: ContextQuery | str, **options: Any) -> ContextBundle:
        self._next()
        if isinstance(query, str):
            query = ContextQuery(text=query, **options)
        elif options:
            query = query.model_copy(update=options)
        if query.account_id is None and self.scope.account_id is not None:
            query = query.model_copy(update={"account_id": self.scope.account_id})
        if self._memory is None:
            bundle = ContextBundle()
        else:
            bundle = await self._run("memory", self._memory.assemble(query, scope=self.scope))
        self.add_taint(bundle.provenance)
        self.effects.append(("retrieve", query.text, bundle))
        return bundle

    async def remember(self, write: MemoryWrite) -> MemoryWriteResult:
        seq = self._next()
        if self._memory is None:
            result = MemoryWriteResult(accepted=False, reasons=["no memory configured"])
        else:
            # Every call has its own origin, so two writes from one test are two items.
            origin = f"local:{self._local_id}/{self.visit_id}#{seq}"
            result = await self._run(
                write.layer.value,
                self._memory.remember(write, scope=self.scope, provenance=self.taint, origin=origin),
            )
        self.effects.append(("remember", write.key or "", result))
        return result

    async def sleep(self, seconds: float) -> None:
        self._next()
        await self._clock.sleep(seconds)

    async def wait_signal(self, name: str, *, timeout: float | None = None) -> Any:
        self._next()
        return self._signals.pop(name, None)

    async def now(self) -> float:
        self._next()
        return self._clock.now()

    def random(self) -> float:
        return self._rng.random()

    def uuid(self) -> str:
        return stable_id("id", self.run_id, self.visit_id, str(self._next()))

    def elapsed(self) -> float:
        return self._clock.now() - self._started

    async def pinned(self, key: str, loader: Callable[[], Awaitable[Any]]) -> Any:
        if key not in self._pins:
            self._pins[key] = to_jsonable(await loader())
        return self._pins[key]

    async def emit(self, name: str, payload: Mapping[str, Any] | None = None) -> None:
        self.events.append((name, dict(payload or {})))

    @property
    def usage(self) -> BudgetUsage:
        return self._usage


# -- pytest fixtures ----------------------------------------------------------------------

try:  # pytest is only needed when this module is used as a plugin
    import pytest
except ImportError:  # pragma: no cover
    pytest = None  # type: ignore[assignment]

PG_DSN_ENV = "HONEYGUIDE_TEST_PG_DSN"


async def open_test_database(kind: str) -> tuple[Database, Callable[[], Awaitable[None]]]:
    """Open an isolated database of the given kind. Returns it with a cleanup coroutine."""
    if kind == "sqlite":
        sqlite_db = SqliteDatabase(":memory:")
        await sqlite_db.open()
        return sqlite_db, sqlite_db.close

    dsn = os.environ.get(PG_DSN_ENV)
    if not dsn:
        raise ConfigurationError(f"{PG_DSN_ENV} is not set")
    from .db.postgres import PostgresDatabase

    schema = f"hgtest_{uuid.uuid4().hex[:12]}"
    pg_db = PostgresDatabase(dsn, schema=schema, max_size=8)
    await pg_db.open()

    async def cleanup() -> None:
        try:
            await pg_db.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')
        finally:
            await pg_db.close()

    return pg_db, cleanup


if pytest is not None:

    def _db_params() -> list[Any]:
        # No custom mark here: this module is imported by projects that do not register
        # one, and pytest warns about (or, with --strict-markers, refuses) marks it does
        # not know.
        params: list[Any] = [pytest.param("sqlite", id="sqlite")]
        marks = [] if os.environ.get(PG_DSN_ENV) else [pytest.mark.skip(reason=f"{PG_DSN_ENV} is not set")]
        params.append(pytest.param("postgres", id="postgres", marks=marks))
        return params

    @pytest.fixture(params=_db_params())
    async def db(request: Any) -> AsyncIterator[Database]:
        """An empty, isolated database. Runs each test on SQLite and (when configured) on Postgres."""
        database, cleanup = await open_test_database(request.param)
        try:
            yield database
        finally:
            await cleanup()

    @pytest.fixture
    def fake_clock() -> FakeClock:
        return FakeClock()

    @pytest.fixture(autouse=True)
    def _disarm_crashpoints() -> Iterator[None]:
        yield
        crashpoints.disarm()

    @pytest.fixture
    def scope() -> Scope:
        return Scope.system("tenant-a")
