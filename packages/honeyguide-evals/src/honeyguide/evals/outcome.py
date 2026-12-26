"""What one attempt at an eval case produced.

An :class:`Outcome` is the same shape whatever was evaluated: a Honeyguide workflow, one
model, or a function from another framework. Scorers read outcomes and nothing else, so
a check written once works for all of them.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from honeyguide.core.canonical import to_jsonable
from honeyguide.core.trace import Trace

__all__ = ["ModelUse", "Outcome", "Step", "Usage"]


class Step(BaseModel):
    """One thing the system under test did: a model call, a tool call, a write."""

    model_config = ConfigDict(extra="forbid")

    kind: str
    """``model``, ``tool``, ``action``, ``lookup``, ``query``, ``retrieve``, ``remember``,
    ``step`` or a kind of your own."""
    name: str = ""
    """What was called: the tool, the action, the task type of a model call, or
    ``connector:object`` for a lookup."""
    input: Any = None
    """What it was called with."""
    output: Any = None
    """What came back."""
    error: str | None = None
    """Why it failed, when it did."""
    node: str = ""
    """The workflow node that made the call. Empty outside a workflow."""
    status: Literal["completed", "failed", "in_flight"] = "completed"
    """How the call ended. ``in_flight`` means the run stopped while it was open."""
    stage: str | None = None
    """For a write that was still open when the run stopped: how far it had come, for
    example ``awaiting_approval``."""
    partly_written: bool = False
    """For an action that writes several records and was still open when the run stopped:
    some of them were written."""


class Usage(BaseModel):
    """What an attempt consumed."""

    model_config = ConfigDict(extra="forbid")

    model_calls: int = 0
    """How many model calls were made."""
    tool_calls: int = 0
    """How many tool calls were made."""
    tokens: int = 0
    """Input and output tokens of all model calls."""
    cost_usd: float = 0.0
    """What the model calls cost."""


class ModelUse(BaseModel):
    """What the model calls of one task type added up to in an attempt."""

    model_config = ConfigDict(extra="forbid")

    model: str
    """The model that served the task type. When several did, the last one."""
    calls: int = 0
    """How many calls of this task type completed."""
    cost_usd: float = 0.0
    """What they cost together."""
    latency_ms: float = 0.0
    """How long they took together."""


class Outcome(BaseModel):
    """The result of one attempt, as scorers see it."""

    model_config = ConfigDict(extra="forbid", arbitrary_types_allowed=True)

    output: Any = None
    """The answer: the result of a workflow run, the reply of a model, the return value of
    a function."""
    status: str = "completed"
    """``completed`` when the system finished its work. A workflow reports its run status
    (``failed``, ``stopped``, ``escalated``, ``waiting``, ``cancelled``); ``error`` means
    the attempt itself raised."""
    error: str | None = None
    """The error message, when there is one."""
    state: dict[str, Any] = Field(default_factory=dict)
    """The final state of a workflow run."""
    steps: list[Step] = Field(default_factory=list)
    """What the system did, in order. Checks on the trajectory read this."""
    usage: Usage = Field(default_factory=Usage)
    """Calls, tokens and cost."""
    latency_ms: float = 0.0
    """How long the attempt took."""
    model_use: dict[str, ModelUse] = Field(default_factory=dict)
    """The model calls by task type: which model served it, how often and at what cost."""
    trace: Trace | None = Field(default=None, exclude=True)
    """The trace of the run, when the target was a workflow."""
    artifacts: dict[str, Any] = Field(default_factory=dict, exclude=True)
    """Objects the target hands to checks, such as the simulated system the run wrote to.
    They are not saved with the results."""

    @classmethod
    def from_trace(cls, trace: Trace, *, artifacts: Mapping[str, Any] | None = None) -> Outcome:
        """Build the outcome of a workflow run from its trace."""
        run = trace.run
        steps: list[Step] = []
        model_use: dict[str, ModelUse] = {}
        stages: dict[tuple[str, int], str] = {}
        partly_written: set[tuple[str, int]] = set()
        for event in trace.action_stages():
            # Every stage event carries the state the action was in. The last one of a
            # call says how far a write had come when the run stopped.
            state = event.payload.get("state") or event.payload.get("stage")
            if event.visit is not None and state:
                call_id = (event.visit, int(event.payload.get("call", -1)))
                stages[call_id] = str(state)
                if event.payload.get("stage") == "part_written":
                    partly_written.add(call_id)
        for call in trace.ordered_calls():
            error = call.error or {}
            steps.append(
                Step(
                    kind=call.kind,
                    name=call.name,
                    input=call.input,
                    output=call.output,
                    error=str(error.get("message") or error.get("type") or "") or None if error else None,
                    node=call.node,
                    status=call.status,
                    stage=stages.get((call.visit, call.call))
                    if call.kind == "action" and call.status == "in_flight"
                    else None,
                    partly_written=call.status == "in_flight" and (call.visit, call.call) in partly_written,
                )
            )
            if call.kind == "model" and isinstance(call.output, Mapping) and call.output.get("model"):
                use = model_use.setdefault(call.name, ModelUse(model=str(call.output["model"])))
                use.model = str(call.output["model"])
                use.calls += 1
                use.cost_usd += float(call.output.get("cost_usd") or 0.0)
                use.latency_ms += float(call.output.get("latency_ms") or 0.0)
        used = trace.usage()
        run_error = run.error or {}
        started = run.started_at if run.started_at is not None else run.created_at
        ended = run.ended_at if run.ended_at is not None else run.updated_at
        return cls(
            output=run.result,
            status=run.status.value,
            error=str(run_error.get("message") or run_error.get("type") or "") or None if run_error else None,
            state=trace.final_state,
            steps=steps,
            usage=Usage(
                model_calls=used.model_calls,
                tool_calls=used.tool_calls,
                tokens=used.tokens,
                cost_usd=used.cost_usd,
            ),
            latency_ms=max(0.0, (ended - started) * 1000),
            model_use=model_use,
            trace=trace,
            artifacts=dict(artifacts or {}),
        )

    @classmethod
    def of(cls, value: Any) -> Outcome:
        """Turn whatever a function returned into an outcome.

        An :class:`Outcome` is returned as it is and a :class:`~honeyguide.core.trace.Trace`
        is read with :meth:`from_trace`. Anything else is the output of a completed attempt.
        """
        if isinstance(value, Outcome):
            return value
        if isinstance(value, Trace):
            return cls.from_trace(value)
        return cls(output=to_jsonable(value))

    @property
    def models(self) -> dict[str, str]:
        """Which model served each task type."""
        return {task_type: use.model for task_type, use in self.model_use.items()}

    # -- reading the trajectory ---------------------------------------------------------------

    def steps_of(self, kind: str, name: str | None = None) -> list[Step]:
        """The steps of one kind, and of one name when it is given."""
        return [step for step in self.steps if step.kind == kind and (name is None or step.name == name)]

    def tool_calls(self, name: str | None = None) -> list[Step]:
        """The tool calls, or the calls of one tool."""
        return self.steps_of("tool", name)

    def model_calls(self, task_type: str | None = None) -> list[Step]:
        """The model calls, or those of one task type."""
        return self.steps_of("model", task_type)

    def actions(self, name: str | None = None) -> list[Step]:
        """The proposed writes, or those of one action."""
        return self.steps_of("action", name)

    def text(self) -> str:
        """The output as text: a string as it is, anything else as JSON."""
        if isinstance(self.output, str):
            return self.output
        if self.output is None:
            return ""
        import json

        return json.dumps(to_jsonable(self.output), sort_keys=True, ensure_ascii=False)
