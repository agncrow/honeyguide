"""What an eval suite runs: a workflow, a model, or any function.

A target takes a case and returns an :class:`~honeyguide.evals.Outcome`.

* :class:`WorkflowTarget` runs a Honeyguide workflow on a runtime that you build for the
  attempt, and reads the outcome from the run's trace.
* :class:`ModelTarget` asks one model, through any model gateway.
* :class:`CallableTarget` calls a function. That is how an agent built with something
  else is evaluated.
"""

from __future__ import annotations

import asyncio
import inspect
import random
import time
import zlib
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Protocol, runtime_checkable

from honeyguide.core.clock import Clock, FakeClock, SystemClock
from honeyguide.core.db import Database, connect
from honeyguide.core.errors import ConfigurationError
from honeyguide.core.journal import RunRecord, RunStatus
from honeyguide.core.llm import CallContext, Message, ModelGateway, ModelRequest
from honeyguide.core.scope import Principal, Scope
from honeyguide.runtime import Runtime
from honeyguide.runtime.replay import RecordedReplay

from .outcome import ModelUse, Outcome, Step, Usage

if TYPE_CHECKING:
    from .case import EvalCase
    from .review import ReviewQueue

__all__ = [
    "BuildFunction",
    "CallableTarget",
    "EvalEnv",
    "EventHandler",
    "ModelTarget",
    "Target",
    "WorkflowTarget",
    "as_target",
]

EVIDENCE_KINDS = frozenset({"tool", "lookup", "query", "retrieve", "step", "time", "timer", "signal"})
"""The calls that the ``evidence`` replay mode answers from the recording: everything a
run read or waited for. Model calls, writes and memory writes run again."""


@dataclass
class EvalEnv:
    """What one attempt runs in: its own database, its clock and a place for shared objects."""

    suite: str
    """The suite's name."""
    case_id: str
    """The case's id."""
    attempt: int
    """The number of this attempt at the case, from 1."""
    scope: Scope
    """The tenant and principal the attempt is made for."""
    clock: Clock = field(default_factory=SystemClock)
    """The clock of this attempt."""
    judge: ModelGateway | None = None
    """The model gateway that judges use when they were given none of their own."""
    review_queue: ReviewQueue | None = None
    """Where checks that need a person put their questions."""
    artifacts: dict[str, Any] = field(default_factory=dict)
    """Objects the target shares with checks and events, such as the simulated system of
    record under ``crm`` or the action plane under ``plane``."""
    _db: Database | None = field(default=None, repr=False)
    _cleanups: list[Callable[[], Awaitable[None] | None]] = field(default_factory=list, repr=False)

    @property
    def seed(self) -> int:
        """A number that is the same every time this attempt of this case is run."""
        return zlib.crc32(f"{self.suite}/{self.case_id}/{self.attempt}".encode())

    def random(self) -> random.Random:
        """A random generator seeded for this attempt, for stand-ins that should vary
        between attempts and still give the same results on every run of the suite."""
        return random.Random(self.seed)

    async def database(self) -> Database:
        """An empty SQLite database in memory that belongs to this attempt.

        It is opened on first use and closed when the attempt ends, so attempts never see
        each other's records.
        """
        if self._db is None:
            self._db = connect("sqlite://")
            await self._db.open()
        return self._db

    def on_close(self, cleanup: Callable[[], Awaitable[None] | None]) -> None:
        """Register something to run when the attempt ends."""
        self._cleanups.append(cleanup)

    async def aclose(self) -> None:
        """Run the registered clean-ups, the last one first, and close the attempt's database.

        A clean-up that raises does not keep the others from running. Its error is raised
        at the end, the first one when there are several.
        """
        problem: Exception | None = None
        while self._cleanups:
            try:
                result = self._cleanups.pop()()
                if inspect.isawaitable(result):
                    await result
            except Exception as exc:
                problem = problem or exc
        if self._db is not None:
            await self._db.close()
            self._db = None
        if problem is not None:
            raise problem


@runtime_checkable
class Target(Protocol):
    """Anything an eval suite can run."""

    name: str

    async def run(self, case: EvalCase, env: EvalEnv) -> Outcome:
        """Make one attempt at a case."""
        ...


def _failure(exc: BaseException) -> Outcome:
    return Outcome(status="error", error=f"{type(exc).__name__}: {exc}")


class CallableTarget:
    """Evaluates a function.

    ::

        async def answer(question: dict) -> str:
            return await my_agent.run(question["text"])


        target = CallableTarget(answer)

    The function gets the case's input and returns the answer. Whatever it returns
    becomes the output. To let checks see more than the answer, return an
    :class:`Outcome` with the steps the agent took, its usage and its status.

    * ``with_case=True`` calls ``function(case, env)`` instead, for functions that need
      the fixtures of the case or the database of the attempt.
    * ``in_thread=True`` runs a blocking function in a worker thread.

    An exception ends the attempt with the status ``error``.
    """

    def __init__(
        self,
        function: Callable[..., Any],
        *,
        name: str | None = None,
        with_case: bool = False,
        in_thread: bool = False,
    ) -> None:
        self._function = function
        self._with_case = with_case
        self._in_thread = in_thread
        self.name = name or getattr(function, "__name__", "function")

    async def run(self, case: EvalCase, env: EvalEnv) -> Outcome:
        arguments = (case, env) if self._with_case else (case.input,)
        started = time.perf_counter()
        try:
            if self._in_thread:
                value = await asyncio.to_thread(self._function, *arguments)
            else:
                value = self._function(*arguments)
            if inspect.isawaitable(value):
                value = await value
            outcome = Outcome.of(value)
        except Exception as exc:
            outcome = _failure(exc)
        if outcome.latency_ms == 0:
            outcome.latency_ms = (time.perf_counter() - started) * 1000
        return outcome


BuildFunction = Callable[["EvalCase", EvalEnv], "Runtime | Awaitable[Runtime]"]
"""Builds the runtime for one attempt. See :class:`WorkflowTarget`."""

EventHandler = Callable[[Runtime, RunRecord, Mapping[str, Any], EvalEnv], "Awaitable[None] | None"]
"""Handles one kind of event of a case while a run waits. See :class:`WorkflowTarget`."""


def _principal(value: Any) -> Principal:
    if isinstance(value, Principal):
        return value
    if isinstance(value, str):
        return Principal(id=value, roles=("approver",))
    if isinstance(value, Mapping):
        return Principal.model_validate(dict(value))
    return Principal(id="eval-approver", roles=("approver",))


class WorkflowTarget:
    """Evaluates a Honeyguide workflow.

    ::

        async def build(case: EvalCase, env: EvalEnv) -> Runtime:
            runtime = Runtime(await env.database(), model=my_gateway, clock=env.clock)
            await runtime.migrate()
            runtime.register(build_graph())
            return runtime


        target = WorkflowTarget("support-desk", build)

    ``build`` is called for every attempt, so every attempt starts from an empty database
    and from the fixtures of its case. Put what checks should be able to look at into
    ``env.artifacts``.

    The run is started in ``eval`` mode, in which governed writes reach simulated
    connectors only. Its trace becomes the outcome: the result, the final state, every
    call, the usage and which model served which task type.

    ``input_trust`` labels the input of every run, as ``Runtime.start`` does: pass
    ``"external"`` when the inputs of your cases stand for text from outside the tenant.

    A case made from a recorded run is replayed against the recording, as its ``replay``
    setting says: see :func:`~honeyguide.evals.case_from_trace`. The replay's counters
    (how many calls were served, where it left the recording) are in
    ``outcome.artifacts["replay"]``. In the ``evidence`` mode writes run again, against
    whatever ``build`` has set up, so seed the simulated system of record there.

    When the run waits, the ``events`` of the case say what happens next, one at a time:

    * ``{"signal": "reviewed", "payload": {...}}`` sends a signal;
    * ``{"advance": 3600}`` moves the attempt's clock forward, which needs a fake clock;
    * ``{"approve": "dana"}`` and ``{"reject": "dana"}`` decide every pending approval as
      that person. The action plane has to be in ``env.artifacts["plane"]``.

    ``events`` adds kinds of your own: a mapping from the key of an event to a function
    that gets the runtime, the run, the event and the environment. A run that still waits
    when the events are used up ends the attempt with the status ``waiting``.
    """

    def __init__(
        self,
        workflow: str | None,
        build: BuildFunction,
        *,
        version: str | None = None,
        mode: str = "eval",
        input_trust: str = "user",
        events: Mapping[str, EventHandler] | None = None,
        name: str | None = None,
    ) -> None:
        self.workflow = workflow
        self._build = build
        self._version = version
        self._mode = mode
        self._input_trust = input_trust
        self._handlers: dict[str, EventHandler] = {
            "signal": self._signal,
            "advance": self._advance,
            "approve": self._approve,
            "reject": self._approve,
            **dict(events or {}),
        }
        self.name = name or workflow or "workflow"

    # -- built-in events ----------------------------------------------------------------------

    @staticmethod
    async def _signal(runtime: Runtime, record: RunRecord, event: Mapping[str, Any], env: EvalEnv) -> None:
        scope = env.scope
        await runtime.signal(record.run_id, str(event["signal"]), event.get("payload") or {}, scope=scope)

    @staticmethod
    async def _advance(runtime: Runtime, record: RunRecord, event: Mapping[str, Any], env: EvalEnv) -> None:
        if not isinstance(env.clock, FakeClock):
            raise ConfigurationError(
                "an 'advance' event needs a fake clock: run the suite with clock=FakeClock"
            )
        env.clock.advance(float(event["advance"]))

    @staticmethod
    async def _approve(runtime: Runtime, record: RunRecord, event: Mapping[str, Any], env: EvalEnv) -> None:
        plane = env.artifacts.get("plane")
        approvals = env.artifacts.get("approvals") or getattr(plane, "approvals", None)
        if approvals is None:
            raise ConfigurationError(
                "an 'approve' or 'reject' event needs the action plane in env.artifacts['plane']"
            )
        approve = "approve" in event
        who = Scope(
            tenant_id=record.tenant_id,
            principal=_principal(event["approve" if approve else "reject"]),
            account_id=record.account_id,
        )
        comment = str(event.get("comment") or "")
        for request in await approvals.list_requests(tenant_id=record.tenant_id):
            if approve:
                await approvals.approve(request.approval_id, scope=who, comment=comment)
            else:
                await approvals.reject(request.approval_id, scope=who, comment=comment)
        tick = getattr(plane, "tick", None)
        if tick is not None:
            await tick()

    # -- the run ------------------------------------------------------------------------------

    async def run(self, case: EvalCase, env: EvalEnv) -> Outcome:
        try:
            built = self._build(case, env)
            runtime = await built if inspect.isawaitable(built) else built
        except Exception as exc:
            return _failure(exc)
        workflow = self.workflow or (case.trace.run.workflow if case.trace is not None else None)
        if not workflow:
            raise ConfigurationError(f"case {case.id}: the target names no workflow to run")

        replay: RecordedReplay | None = None
        mode = self._mode
        if case.trace is not None and case.replay == "recorded":
            replay = RecordedReplay(case.trace)
            mode = "replay"
        elif case.trace is not None and case.replay == "evidence":
            replay = RecordedReplay(case.trace, kinds=EVIDENCE_KINDS, match="position", on_miss="live")

        tags = {"eval.suite": env.suite, "eval.case": case.id, "eval.attempt": str(env.attempt)}
        try:
            record = await runtime.start(
                workflow,
                case.input,
                scope=env.scope,
                version=self._version,
                mode=mode,
                budget=case.budget,
                tags=tags,
                input_trust=self._input_trust,
                replay=replay,
            )
            record = await runtime.drive(record.run_id)
            for event in case.events:
                if record.status is not RunStatus.WAITING:
                    break
                handler = next((self._handlers[key] for key in event if key in self._handlers), None)
                if handler is None:
                    raise ConfigurationError(
                        f"case {case.id}: no handler for the event {dict(event)!r} "
                        f"(known: {', '.join(sorted(self._handlers))})"
                    )
                result = handler(runtime, record, event, env)
                if inspect.isawaitable(result):
                    await result
                record = await runtime.drive(record.run_id)
            trace = await runtime.trace(record.run_id)
        except ConfigurationError:
            raise
        except Exception as exc:
            return _failure(exc)
        if replay is not None:
            env.artifacts["replay"] = replay.stats
        return Outcome.from_trace(trace, artifacts=env.artifacts)


class ModelTarget:
    """Evaluates one model, or whatever a model gateway chooses.

    ::

        target = ModelTarget(router, task_type="ticket_kind", model="small")

    The case's input becomes the request: a string is the user's message, and a table may
    hold ``prompt`` and ``system``, or a whole request with ``messages``. ``request``
    replaces that with a function of your own that builds the
    :class:`~honeyguide.core.ModelRequest` from the case.

    ``model`` pins the call to one model of the gateway, which is how the same cases are
    run against several models. Without it the gateway chooses, and the outcome says
    which model answered.

    The output is the parsed value of a structured answer, and the text otherwise. Tool
    calls the model asks for are listed as steps of kind ``tool``, although nothing runs
    them here.
    """

    def __init__(
        self,
        gateway: ModelGateway,
        *,
        task_type: str | None = None,
        model: str | None = None,
        system: str | None = None,
        request: Callable[[EvalCase], ModelRequest] | None = None,
        name: str | None = None,
    ) -> None:
        self._gateway = gateway
        self.task_type = task_type
        self.model = model
        self._system = system
        self._request = request
        self.name = name or model or task_type or "model"

    def with_model(self, model: str | None) -> ModelTarget:
        """The same target pinned to another model."""
        return ModelTarget(
            self._gateway,
            task_type=self.task_type,
            model=model,
            system=self._system,
            request=self._request,
        )

    def request_for(self, case: EvalCase) -> ModelRequest:
        """The request a case turns into."""
        if self._request is not None:
            request = self._request(case)
        elif isinstance(case.input, ModelRequest):
            request = case.input
        elif isinstance(case.input, Mapping) and "messages" in case.input:
            request = ModelRequest.model_validate(dict(case.input))
        else:
            if isinstance(case.input, Mapping) and "prompt" in case.input:
                extra = {key: value for key, value in case.input.items() if key not in ("prompt", "system")}
                prompt, system = str(case.input["prompt"]), case.input.get("system") or self._system
            else:
                import json

                extra = {}
                system = self._system
                prompt = case.input if isinstance(case.input, str) else json.dumps(case.input, sort_keys=True)
            messages = [Message.system(str(system))] if system else []
            messages.append(Message.user(prompt))
            request = ModelRequest.model_validate({"messages": messages, **extra})
        updates: dict[str, Any] = {}
        if self.task_type is not None and request.task_type == "default":
            updates["task_type"] = self.task_type
        if self.model is not None:
            updates["model"] = self.model
        return request.model_copy(update=updates) if updates else request

    async def run(self, case: EvalCase, env: EvalEnv) -> Outcome:
        request = self.request_for(case)
        started = time.perf_counter()
        try:
            response = await self._gateway.complete(
                request, scope=env.scope, context=CallContext(workflow=f"eval:{env.suite}")
            )
        except Exception as exc:
            return _failure(exc)
        elapsed = (time.perf_counter() - started) * 1000
        steps = [
            Step(
                kind="model",
                name=request.task_type,
                input=request.model_dump(mode="json", exclude_defaults=True),
                output=response.model_dump(mode="json", exclude_defaults=True),
            )
        ]
        steps.extend(Step(kind="tool", name=call.name, input=call.arguments) for call in response.tool_calls)
        return Outcome(
            output=response.parsed if response.parsed is not None else response.content,
            status="completed",
            state={"finish_reason": response.finish_reason},
            steps=steps,
            usage=Usage(model_calls=1, tokens=response.usage.total, cost_usd=response.cost_usd),
            latency_ms=response.latency_ms or elapsed,
            model_use={
                request.task_type: ModelUse(
                    model=response.model,
                    calls=1,
                    cost_usd=response.cost_usd,
                    latency_ms=response.latency_ms or elapsed,
                )
            }
            if response.model
            else {},
        )


def as_target(value: Any) -> Target:
    """Turn a target, or a plain function, into a target."""
    if isinstance(value, Target):
        return value
    if callable(value):
        return CallableTarget(value)
    raise ConfigurationError(f"{value!r} is neither a target nor a function")
