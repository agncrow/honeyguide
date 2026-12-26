"""The trace format, which is also the evaluation format.

A :class:`Trace` is a run's header plus its journal events. The same record describes a
run in production, in a test and in a replay. That is what lets a bad production run
become a regression case with one command: the trace already contains every model
response, tool result and lookup the run saw.

The views on this class (:meth:`Trace.calls`, :meth:`Trace.visits`, :meth:`Trace.spans`)
are derived from the events and never stored.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Callable, Iterable
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from .actions import ActionResult
from .budget import BudgetUsage
from .canonical import canonical_json, content_hash
from .journal import CallKind, EventType, JournalEvent, RunRecord
from .redaction import Redactor

__all__ = [
    "TRACE_SCHEMA_VERSION",
    "CallView",
    "Divergence",
    "Span",
    "Trace",
    "VisitView",
    "node_of_visit",
    "visit_sort_key",
]

TRACE_SCHEMA_VERSION = "honeyguide.trace/v1"

_VISIT_PART = re.compile(r"^(\d+)\.(\d+):(.+)$")


def node_of_visit(visit: str) -> str:
    """The node name of a visit id such as ``3.0:assign`` or ``2.0:team/1.1:research``."""
    last = visit.rsplit("/", 1)[-1]
    match = _VISIT_PART.match(last)
    return match.group(3) if match else last


def visit_sort_key(visit: str) -> tuple[tuple[int, int, str], ...]:
    """Sort key that orders visits by superstep and task index, independent of timing."""
    key: list[tuple[int, int, str]] = []
    for part in visit.split("/"):
        match = _VISIT_PART.match(part)
        if match:
            key.append((int(match.group(1)), int(match.group(2)), match.group(3)))
        else:
            key.append((0, 0, part))
    return tuple(key)


class CallView(BaseModel):
    """One journaled call (a step, model call, tool call, lookup, action, ...)."""

    model_config = ConfigDict(extra="forbid")

    ordinal: int
    """Position among the run's calls, in the order they started."""
    visit: str
    node: str
    call: int
    kind: str
    name: str
    input: Any = None
    input_hash: str = ""
    output: Any = None
    error: dict[str, Any] | None = None
    status: Literal["completed", "failed", "in_flight"] = "in_flight"
    attempts: int = 1
    started_seq: int = 0
    ended_seq: int | None = None
    started_ts: float = 0.0
    ended_ts: float | None = None
    meta: dict[str, Any] = Field(default_factory=dict)

    @property
    def key(self) -> str:
        return f"{self.visit}#{self.call}"

    @property
    def duration_ms(self) -> float | None:
        if self.ended_ts is None:
            return None
        return max(0.0, (self.ended_ts - self.started_ts) * 1000.0)

    @property
    def label(self) -> str:
        return f"{self.node}/{self.kind}:{self.name}"

    @property
    def result(self) -> Any:
        """What the call returned, without what is different every time a call is made.

        Two runs are compared by what was answered and what was written. A model that
        gives the same answer twice still reports another latency, and the same write
        made in two runs has two ids and two receipts. So of a model call the text, the
        tool calls, the structured answer and the finish reason count. Of a proposed
        write the action, how it ended, the reasons, what the policy decided and the
        change count. Every other call counts as a whole.
        """
        output = self.output
        if not isinstance(output, dict):
            return output
        if self.kind == CallKind.MODEL.value:
            calls = output.get("tool_calls") or []
            return {
                "content": output.get("content"),
                "tool_calls": [
                    {"name": call.get("name"), "arguments": call.get("arguments")}
                    for call in calls
                    if isinstance(call, dict)
                ],
                "parsed": output.get("parsed"),
                "finish_reason": output.get("finish_reason"),
            }
        if self.kind == CallKind.ACTION.value:
            diff = output.get("diff")
            change = None
            if isinstance(diff, dict):
                keys = ("connector", "object_type", "record_id", "operation", "changes")
                change = {key: diff.get(key) for key in keys}
            return {
                "action": output.get("action"),
                "status": output.get("status"),
                "reasons": output.get("reasons"),
                "shadow": output.get("shadow"),
                "decision": output.get("decision"),
                "diff": change,
            }
        return output


class VisitView(BaseModel):
    """One execution of a node."""

    model_config = ConfigDict(extra="forbid")

    visit: str
    node: str
    kind: str = "function"
    superstep: int = 0
    status: Literal["completed", "failed", "in_flight"] = "in_flight"
    started_ts: float = 0.0
    ended_ts: float | None = None
    update: dict[str, Any] = Field(default_factory=dict)
    goto: list[Any] | None = None
    terminal: dict[str, Any] | None = None
    handoff: dict[str, Any] | None = None
    error: dict[str, Any] | None = None
    taint: dict[str, Any] | None = None


class Span(BaseModel):
    """A span derived from the journal, shaped for OpenTelemetry export."""

    model_config = ConfigDict(extra="forbid")

    span_id: str
    parent_id: str | None
    name: str
    start: float
    end: float
    attributes: dict[str, Any] = Field(default_factory=dict)
    ok: bool = True


class Divergence(BaseModel):
    """The first point at which two runs of the same case took different paths."""

    model_config = ConfigDict(extra="forbid")

    index: int
    """Position in the canonical call order at which the runs differ."""
    reason: Literal["call", "input", "output", "missing_left", "missing_right", "status"]
    left: CallView | None = None
    right: CallView | None = None

    def describe(self) -> str:
        left = self.left.label if self.left else "(run ended)"
        right = self.right.label if self.right else "(run ended)"
        if self.reason == "call":
            return f"call {self.index}: {left} vs {right}"
        if self.reason == "input":
            return f"call {self.index}: {left} was called with different input"
        if self.reason == "output":
            return f"call {self.index}: {left} returned a different result"
        if self.reason == "status":
            return f"call {self.index}: {left} ended differently"
        return f"call {self.index}: {left} vs {right}"


def _span_id(*parts: str) -> str:
    return hashlib.sha256("\x1f".join(parts).encode()).hexdigest()[:16]


class Trace(BaseModel):
    """A complete record of one run."""

    model_config = ConfigDict(extra="forbid")

    schema_version: Literal["honeyguide.trace/v1"] = "honeyguide.trace/v1"
    run: RunRecord
    events: list[JournalEvent] = Field(default_factory=list)

    # -- serialization ------------------------------------------------------------------

    def to_json(self, *, indent: int | None = None) -> str:
        return self.model_dump_json(indent=indent)

    @classmethod
    def from_json(cls, text: str | bytes) -> Trace:
        return cls.model_validate_json(text)

    def fingerprint(self) -> str:
        """A hash of the run's trajectory: which calls were made, with which inputs and results.

        Two runs with the same fingerprint took the same path and saw the same data.
        Timestamps and ids do not affect it, and neither does what a call reports
        besides its result, such as the latency of a model call (see :attr:`CallView.result`).
        """
        items = [
            [c.visit, c.call, c.kind, c.name, c.input_hash, c.status, content_hash(c.result)]
            for c in self.ordered_calls()
        ]
        return content_hash({"calls": items, "status": self.run.status.value, "result": self.run.result})

    # -- views ----------------------------------------------------------------------------

    def events_of(self, *types: EventType | str) -> list[JournalEvent]:
        wanted = {str(t.value if isinstance(t, EventType) else t) for t in types}
        return [event for event in self.events if event.type in wanted]

    def calls(self, kind: CallKind | str | None = None) -> list[CallView]:
        """All journaled calls, in the order they started."""
        by_key: dict[tuple[str, int], CallView] = {}
        order: list[tuple[str, int]] = []
        for event in self.events:
            if not event.type.startswith("call.") or event.visit is None:
                continue
            payload = event.payload
            key = (event.visit, int(payload.get("call", -1)))
            view = by_key.get(key)
            if event.type == EventType.CALL_STARTED:
                if view is None:
                    view = CallView(
                        ordinal=len(order),
                        visit=event.visit,
                        node=node_of_visit(event.visit),
                        call=key[1],
                        kind=str(payload.get("kind", "")),
                        name=str(payload.get("name", "")),
                        input=payload.get("input"),
                        input_hash=str(payload.get("input_hash", "")),
                        started_seq=event.seq,
                        started_ts=event.ts,
                        attempts=int(payload.get("attempt", 1)),
                    )
                    by_key[key] = view
                    order.append(key)
                else:
                    view.attempts = max(view.attempts, int(payload.get("attempt", view.attempts + 1)))
            elif view is None:
                continue
            elif event.type == EventType.CALL_RETRY:
                view.attempts = max(view.attempts, int(payload.get("attempt", view.attempts)) + 1)
            elif event.type == EventType.CALL_COMPLETED:
                view.status = "completed"
                view.output = payload.get("output")
                view.ended_seq = event.seq
                view.ended_ts = event.ts
                view.meta = dict(payload.get("meta") or {})
            elif event.type == EventType.CALL_FAILED:
                view.status = "failed"
                view.error = dict(payload.get("error") or {})
                view.ended_seq = event.seq
                view.ended_ts = event.ts
        views = [by_key[key] for key in order]
        if kind is not None:
            wanted = str(kind.value if isinstance(kind, CallKind) else kind)
            views = [view for view in views if view.kind == wanted]
        return views

    def ordered_calls(self) -> list[CallView]:
        """Calls in canonical order: by visit position, then by call number.

        Parallel branches may interleave differently from run to run. This order does not
        depend on timing, so it is the one used to compare two runs.
        """
        return sorted(self.calls(), key=lambda c: (visit_sort_key(c.visit), c.call))

    def visits(self) -> list[VisitView]:
        """Node visits in canonical order: by superstep, then by task index.

        Visits of one superstep run in parallel, so the order in which their events reach
        the journal depends on timing. The canonical order does not.
        """
        by_visit: dict[str, VisitView] = {}
        for event in self.events:
            if event.visit is None or not event.type.startswith("node."):
                continue
            payload = event.payload
            view = by_visit.get(event.visit)
            if event.type == EventType.NODE_STARTED and view is None:
                by_visit[event.visit] = VisitView(
                    visit=event.visit,
                    node=str(payload.get("node", node_of_visit(event.visit))),
                    kind=str(payload.get("kind", "function")),
                    superstep=int(payload.get("superstep", 0)),
                    started_ts=event.ts,
                    handoff=payload.get("handoff"),
                )
            elif view is None:
                continue
            elif event.type == EventType.NODE_COMPLETED:
                view.status = "completed"
                view.ended_ts = event.ts
                view.update = dict(payload.get("update") or {})
                view.goto = payload.get("goto")
                view.terminal = payload.get("terminal")
                view.taint = payload.get("taint")
            elif event.type == EventType.NODE_FAILED:
                view.status = "failed"
                view.ended_ts = event.ts
                view.error = dict(payload.get("error") or {})
        return sorted(by_visit.values(), key=lambda view: visit_sort_key(view.visit))

    def trajectory(self) -> list[str]:
        """The run's path as a list of ``node/kind:name`` labels, in canonical order."""
        return [call.label for call in self.ordered_calls()]

    def node_path(self) -> list[str]:
        """Node names in the order they were visited."""
        return [view.node for view in self.visits()]

    def model_calls(self) -> list[CallView]:
        return self.calls(CallKind.MODEL)

    def tool_calls(self) -> list[CallView]:
        return self.calls(CallKind.TOOL)

    def actions(self) -> list[ActionResult]:
        """Results of every action the run proposed (completed proposals only)."""
        results: list[ActionResult] = []
        for call in self.calls(CallKind.ACTION):
            if call.status == "completed" and isinstance(call.output, dict):
                results.append(ActionResult.model_validate(call.output))
        return results

    def action_stages(self) -> list[JournalEvent]:
        return self.events_of(EventType.ACTION_STAGE)

    def handoffs(self) -> list[dict[str, Any]]:
        """Every handoff envelope that was sent, in journal order."""
        envelopes: list[dict[str, Any]] = []
        for event in self.events:
            payload = event.payload
            if event.type == EventType.NODE_COMPLETED:
                if payload.get("handoff"):
                    envelopes.append(dict(payload["handoff"]))
                for item in payload.get("goto") or []:
                    if isinstance(item, dict) and item.get("handoff"):
                        envelopes.append(dict(item["handoff"]))
            elif event.type == EventType.SUPERSTEP_COMMITTED:
                envelopes.extend(dict(item) for item in payload.get("handoffs") or [])
        return envelopes

    def custom_events(self, name: str | None = None) -> list[JournalEvent]:
        events = self.events_of(EventType.CUSTOM)
        if name is None:
            return events
        return [event for event in events if event.payload.get("name") == name]

    def usage(self) -> BudgetUsage:
        """Tokens, cost and call counts summed over the whole run."""
        usage = BudgetUsage()
        for call in self.calls():
            if call.kind == CallKind.MODEL and call.status == "completed":
                usage.model_calls += 1
                output = call.output if isinstance(call.output, dict) else {}
                tokens = output.get("usage") or {}
                usage.tokens += int(tokens.get("input_tokens", 0)) + int(tokens.get("output_tokens", 0))
                usage.cost_usd += float(output.get("cost_usd", 0.0))
            elif call.kind == CallKind.TOOL:
                usage.tool_calls += 1
        if self.events:
            usage.seconds = max(0.0, self.events[-1].ts - self.events[0].ts)
        return usage

    @property
    def final_state(self) -> dict[str, Any]:
        return dict(self.run.state)

    # -- comparison -----------------------------------------------------------------------

    def first_divergence(self, other: Trace, *, compare_outputs: bool = True) -> Divergence | None:
        """Find the first call at which this run and ``other`` differ, or ``None`` if they agree.

        Calls are compared in order: which call it was, its input, how it ended and, with
        ``compare_outputs``, its result. The result is :attr:`CallView.result`, so two
        runs in which a model gave the same answer agree, whatever the calls took and cost.
        """
        left, right = self.ordered_calls(), other.ordered_calls()
        for index in range(max(len(left), len(right))):
            a = left[index] if index < len(left) else None
            b = right[index] if index < len(right) else None
            if a is None:
                return Divergence(index=index, reason="missing_left", right=b)
            if b is None:
                return Divergence(index=index, reason="missing_right", left=a)
            if (a.node, a.kind, a.name) != (b.node, b.kind, b.name):
                return Divergence(index=index, reason="call", left=a, right=b)
            if a.input_hash != b.input_hash:
                return Divergence(index=index, reason="input", left=a, right=b)
            if a.status != b.status:
                return Divergence(index=index, reason="status", left=a, right=b)
            if compare_outputs and canonical_json(a.result) != canonical_json(b.result):
                return Divergence(index=index, reason="output", left=a, right=b)
        return None

    # -- redaction ------------------------------------------------------------------------

    def redacted(self, redactor: Redactor | None = None) -> Trace:
        """A copy of the trace with sensitive values masked, safe to export or share."""
        redactor = redactor or Redactor()
        events = [
            event.model_copy(update={"payload": redactor.redact(event.payload)}) for event in self.events
        ]
        run = self.run
        principal = run.principal
        if principal.attributes:
            principal = principal.model_copy(update={"attributes": redactor.redact(principal.attributes)})
        # Everything of the header that a person, a system or a model may have written. The
        # ids stay as they are: they say which run this is.
        written = ("input", "state", "result", "error", "pins", "tags", "idempotency_key")
        update = {name: redactor.redact(getattr(run, name)) for name in written}
        return Trace(run=run.model_copy(update={**update, "principal": principal}), events=events)

    # -- OpenTelemetry --------------------------------------------------------------------

    def spans(self) -> list[Span]:
        """Spans for the run, its node visits and its calls, following the OTel GenAI conventions."""
        run = self.run
        start = self.events[0].ts if self.events else run.created_at
        end = self.events[-1].ts if self.events else run.updated_at
        root_id = _span_id(run.run_id)
        spans = [
            Span(
                span_id=root_id,
                parent_id=None,
                name=f"invoke_workflow {run.workflow}",
                start=start,
                end=max(end, start),
                ok=run.status.value not in ("failed",),
                attributes={
                    "gen_ai.operation.name": "invoke_workflow",
                    "gen_ai.workflow.name": run.workflow,
                    "gen_ai.conversation.id": run.run_id,
                    "honeyguide.run.id": run.run_id,
                    "honeyguide.run.status": run.status.value,
                    "honeyguide.run.mode": run.mode,
                    "honeyguide.workflow.version": run.workflow_version,
                    "honeyguide.tenant.id": run.tenant_id,
                },
            )
        ]
        visit_ids: dict[str, str] = {}
        for view in self.visits():
            span_id = _span_id(run.run_id, view.visit)
            visit_ids[view.visit] = span_id
            is_agent = view.kind == "agent"
            attributes: dict[str, Any] = {
                "honeyguide.node.name": view.node,
                "honeyguide.node.kind": view.kind,
                "honeyguide.visit.id": view.visit,
                "honeyguide.superstep": view.superstep,
            }
            if is_agent:
                attributes["gen_ai.operation.name"] = "invoke_agent"
                attributes["gen_ai.agent.name"] = view.node
            spans.append(
                Span(
                    span_id=span_id,
                    parent_id=root_id,
                    name=f"invoke_agent {view.node}" if is_agent else f"node {view.node}",
                    start=view.started_ts,
                    end=max(view.ended_ts or end, view.started_ts),
                    ok=view.status != "failed",
                    attributes=attributes,
                )
            )
        for call in self.calls():
            spans.append(self._call_span(call, visit_ids.get(call.visit, root_id), end))
        return spans

    def _call_span(self, call: CallView, parent_id: str, run_end: float) -> Span:
        attributes: dict[str, Any] = {
            "honeyguide.call.kind": call.kind,
            "honeyguide.call.name": call.name,
            "honeyguide.call.attempts": call.attempts,
            "honeyguide.call.input_hash": call.input_hash,
        }
        name = f"{call.kind} {call.name}"
        output = call.output if isinstance(call.output, dict) else {}
        if call.kind == CallKind.MODEL:
            model = str(output.get("model") or call.name)
            request = call.input if isinstance(call.input, dict) else {}
            usage = output.get("usage") or {}
            name = f"chat {model}"
            attributes.update(
                {
                    "gen_ai.operation.name": "chat",
                    "gen_ai.provider.name": str(output.get("provider", "")),
                    "gen_ai.request.model": str(request.get("model") or model),
                    "gen_ai.response.model": model,
                    "gen_ai.usage.input_tokens": int(usage.get("input_tokens", 0)),
                    "gen_ai.usage.output_tokens": int(usage.get("output_tokens", 0)),
                    "gen_ai.usage.cache_read.input_tokens": int(usage.get("cache_read_tokens", 0)),
                    "gen_ai.usage.cache_creation.input_tokens": int(usage.get("cache_write_tokens", 0)),
                    "gen_ai.response.finish_reasons": [str(output.get("finish_reason", "stop"))],
                    "honeyguide.cost_usd": float(output.get("cost_usd", 0.0)),
                    "honeyguide.task_type": str(request.get("task_type", "")),
                }
            )
            metadata = request.get("metadata") or {}
            if metadata.get("prompt"):
                attributes["gen_ai.prompt.name"] = str(metadata["prompt"])
            if request.get("response_schema"):
                attributes["gen_ai.output.type"] = "json"
        elif call.kind == CallKind.TOOL:
            name = f"execute_tool {call.name}"
            attributes.update(
                {
                    "gen_ai.operation.name": "execute_tool",
                    "gen_ai.tool.name": call.name,
                    "gen_ai.tool.type": "function",
                }
            )
        elif call.kind == CallKind.RETRIEVE:
            name = "retrieval memory"
            attributes["gen_ai.operation.name"] = "retrieval"
            attributes["gen_ai.data_source.id"] = "honeyguide.memory"
        elif call.kind == CallKind.ACTION:
            attributes["honeyguide.action.status"] = str(output.get("status", ""))
            attributes["honeyguide.action.id"] = str(output.get("action_id", ""))
        return Span(
            span_id=_span_id(self.run.run_id, call.visit, str(call.call)),
            parent_id=parent_id,
            name=name,
            start=call.started_ts,
            end=max(call.ended_ts or run_end, call.started_ts),
            ok=call.status != "failed",
            attributes=attributes,
        )

    def to_otlp(self, *, service_name: str = "honeyguide") -> dict[str, Any]:
        """The trace as an OTLP/JSON ``ExportTraceServiceRequest``.

        POST the result to an OTLP HTTP endpoint (``/v1/traces``) to open the run in
        Jaeger, Langfuse, Phoenix or any other OpenTelemetry backend.
        """
        trace_id = hashlib.sha256(self.run.run_id.encode()).hexdigest()[:32]

        def attr(key: str, value: Any) -> dict[str, Any]:
            if isinstance(value, bool):
                return {"key": key, "value": {"boolValue": value}}
            if isinstance(value, int):
                return {"key": key, "value": {"intValue": str(value)}}
            if isinstance(value, float):
                return {"key": key, "value": {"doubleValue": value}}
            if isinstance(value, list | tuple):
                return {
                    "key": key,
                    "value": {"arrayValue": {"values": [{"stringValue": str(v)} for v in value]}},
                }
            return {"key": key, "value": {"stringValue": str(value)}}

        spans = []
        for span in self.spans():
            item: dict[str, Any] = {
                "traceId": trace_id,
                "spanId": span.span_id,
                "name": span.name,
                "kind": 1,
                "startTimeUnixNano": str(int(span.start * 1_000_000_000)),
                "endTimeUnixNano": str(int(span.end * 1_000_000_000)),
                "attributes": [attr(k, v) for k, v in span.attributes.items()],
                "status": {"code": 1 if span.ok else 2},
            }
            if span.parent_id is not None:
                item["parentSpanId"] = span.parent_id
            spans.append(item)
        return {
            "resourceSpans": [
                {
                    "resource": {"attributes": [attr("service.name", service_name)]},
                    "scopeSpans": [{"scope": {"name": "honeyguide"}, "spans": spans}],
                }
            ]
        }


def filter_events(
    events: Iterable[JournalEvent], predicate: Callable[[JournalEvent], bool]
) -> list[JournalEvent]:
    return [event for event in events if predicate(event)]
