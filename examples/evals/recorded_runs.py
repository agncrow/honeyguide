"""Turn a recorded run into eval cases, and see what each way of replaying it catches.

The run is one of the reference application in ``examples/lead-assignment``: lead L-1001
gets Ada as its owner. Its trace holds the input, every call the run made and what came
back, so it is a complete case. It is run again in three ways:

* ``recorded``: every call is answered from the recording. Nothing reaches a model or the
  CRM. The case fails when today's code makes other calls than the recorded run did.
* ``evidence``: what the run read is answered from the recording, and the models are
  asked again. The case fails when the models no longer reach the recorded result on
  the same evidence.
* ``live``: only the input is reused. It is an ordinary case.

Then a change is made: a model that gives every lead to Chiara. The recorded case cannot
see it, because no model is asked. The evidence case does.

Run it from the repository root::

    uv run python examples/evals/recorded_runs.py
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator

from honeyguide.core import (
    CallContext,
    EmbeddingRequest,
    EmbeddingResponse,
    ModelDelta,
    ModelGateway,
    ModelRequest,
    ModelResponse,
    Scope,
    Trace,
)
from honeyguide.core.clock import FakeClock
from honeyguide.evals import (
    EvalCase,
    EvalEnv,
    Outcome,
    Suite,
    WorkflowTarget,
    case_from_trace,
    check,
    run_suite,
)
from honeyguide.evals.checks import state
from honeyguide.runtime import Runtime
from lead_assignment.app import build_app, build_router
from lead_assignment.data import seed
from lead_assignment.evals import target
from lead_assignment.workflow import WORKFLOW


# --8<-- [start:record]
async def record() -> Trace:
    """A run as production would have made it. Its trace is what gets kept."""
    app = await build_app("sqlite://", clock=FakeClock())
    await seed(app.crm, app.memory, "acme")
    run = await app.runtime.run(WORKFLOW, {"lead_id": "L-1001"}, scope=Scope.system("acme", "lead-router"))
    trace = await app.runtime.trace(run.run_id)
    await app.close()
    return trace


# --8<-- [end:record]

answered: dict[str, str] = {}


# --8<-- [start:counted]
@check
def counted(case: EvalCase, outcome: Outcome) -> bool:
    """Not a check of the run: it notes how many calls the recording answered."""
    replay = outcome.artifacts.get("replay")
    if replay is not None:
        answered[case.id] = f"{replay.served} calls from the recording, {replay.live} made again"
    return True


# --8<-- [end:counted]


# --8<-- [start:changed]
class PrefersChiara:
    """A model gateway after a change for the worse: it gives every lead to Chiara."""

    def __init__(self, inner: ModelGateway) -> None:
        self.inner = inner

    async def complete(
        self, request: ModelRequest, *, scope: Scope, context: CallContext | None = None
    ) -> ModelResponse:
        response = await self.inner.complete(request, scope=scope, context=context)
        calls = [
            call.model_copy(update={"arguments": {**call.arguments, "owner_id": "chiara"}})
            if call.name == "propose_lead__assign_owner"
            else call
            for call in response.tool_calls
        ]
        return response.model_copy(update={"tool_calls": calls})

    def stream(
        self, request: ModelRequest, *, scope: Scope, context: CallContext | None = None
    ) -> AsyncIterator[ModelDelta]:
        return self.inner.stream(request, scope=scope, context=context)

    async def embed(
        self, request: EmbeddingRequest, *, scope: Scope, context: CallContext | None = None
    ) -> EmbeddingResponse:
        return await self.inner.embed(request, scope=scope, context=context)


async def build_changed(case: EvalCase, env: EvalEnv) -> Runtime:
    """The application with the changed model, on the data the recorded run started from."""
    database = await env.database()
    router = build_router(database, env.clock)
    env.on_close(router.aclose)
    app = await build_app(database, clock=env.clock, model=PrefersChiara(router))
    await seed(app.crm, app.memory, env.scope.tenant_id)
    env.artifacts.update(plane=app.plane, crm=app.crm)
    return app.runtime


# --8<-- [end:changed]


async def main() -> None:
    trace = await record()
    assert trace.run.result is not None
    assignment = trace.run.result["assignment"]
    print(f"recorded: {' > '.join(trace.node_path())}, {len(trace.calls())} calls")
    print(f"owner {assignment['owner_id']}: {assignment['reason']}")
    print()

    # --8<-- [start:cases]
    same = ("status", "output", "writes", "path")
    suite = Suite(
        "recorded-runs",
        scope=Scope.system("acme", "eval"),
        checks=[counted],
        cases=[
            case_from_trace(trace, id="L-1001:recorded", compare=same),
            case_from_trace(trace, id="L-1001:evidence", compare=same, replay="evidence"),
            case_from_trace(trace, id="L-1001:live", replay="live", expect=[state("owner_id", equals="ada")]),
        ],
    )
    result = await run_suite(suite, target, clock=FakeClock)
    print(result.summary())
    for case_id, line in answered.items():
        print(f"  {case_id}: {line}")
    # --8<-- [end:cases]

    print()
    answered.clear()
    # --8<-- [start:caught]
    result = await run_suite(suite, WorkflowTarget(WORKFLOW, build_changed), clock=FakeClock)
    print(result.summary())
    for case in result.cases:
        for score in case.attempts[0].failed_checks():
            print(f"  {case.case_id}: {score.reason}")
    # --8<-- [end:caught]


if __name__ == "__main__":
    asyncio.run(main())
