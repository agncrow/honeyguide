from __future__ import annotations

from typing import Any

from honeyguide.core import EventType, JournalEvent, Principal, Redactor, RunRecord, RunStatus, Trace
from honeyguide.core.trace import CallView, node_of_visit, visit_sort_key


def make_trace(run_id: str = "run_1", *, model_output: str = "hello", extra_call: bool = False) -> Trace:
    events: list[JournalEvent] = []

    def add(type_: EventType, visit: str | None = None, **payload: Any) -> None:
        events.append(
            JournalEvent(
                run_id=run_id,
                seq=len(events) + 1,
                ts=100.0 + len(events),
                type=type_.value,
                visit=visit,
                payload=payload,
            )
        )

    add(EventType.RUN_CREATED, workflow="wf")
    add(EventType.SUPERSTEP_STARTED, superstep=0)
    add(EventType.NODE_STARTED, "0.0:qualify", node="qualify", kind="agent", superstep=0)
    add(
        EventType.CALL_STARTED,
        "0.0:qualify",
        call=1,
        kind="model",
        name="triage",
        input_hash="h1",
        input={
            "task_type": "triage",
            "model": None,
            "metadata": {"prompt": "qualifier"},
            "api_key": "secret",
        },
        attempt=1,
    )
    add(
        EventType.CALL_COMPLETED,
        "0.0:qualify",
        call=1,
        output={
            "content": model_output,
            "model": "small-1",
            "provider": "acme",
            "usage": {"input_tokens": 10, "output_tokens": 5},
            "cost_usd": 0.01,
            "finish_reason": "stop",
        },
    )
    add(
        EventType.CALL_STARTED,
        "0.0:qualify",
        call=2,
        kind="tool",
        name="lookup",
        input_hash="h2",
        input={},
        attempt=1,
    )
    add(EventType.CALL_RETRY, "0.0:qualify", call=2, attempt=1, error={"type": "TransientError"}, delay=0.1)
    add(EventType.CALL_FAILED, "0.0:qualify", call=2, error={"type": "PermanentError", "message": "nope"})
    if extra_call:
        add(
            EventType.CALL_STARTED,
            "0.0:qualify",
            call=3,
            kind="step",
            name="extra",
            input_hash="h3",
            input={},
            attempt=1,
        )
    add(EventType.NODE_COMPLETED, "0.0:qualify", node="qualify", update={"score": 5}, goto=None)
    add(EventType.CUSTOM, "0.0:qualify", name="note", payload={"x": 1})
    add(EventType.RUN_COMPLETED, result={"score": 5})
    run = RunRecord(
        run_id=run_id,
        tenant_id="t",
        principal=Principal(id="u"),
        workflow="wf",
        workflow_version="1",
        status=RunStatus.COMPLETED,
        input={"lead_id": "L1", "password": "hunter2"},
        state={"score": 5},
        result={"score": 5},
    )
    return Trace(run=run, events=events)


def test_visit_helpers() -> None:
    assert node_of_visit("3.0:assign") == "assign"
    assert node_of_visit("2.0:team/1.1:research") == "research"
    assert visit_sort_key("10.0:a") > visit_sort_key("2.5:b")
    assert visit_sort_key("2.0:team/1.1:x") > visit_sort_key("2.0:team/1.0:y")


def test_call_views() -> None:
    trace = make_trace()
    calls = trace.calls()
    assert [c.label for c in calls] == ["qualify/model:triage", "qualify/tool:lookup"]
    model, tool = calls
    assert model.status == "completed"
    assert model.output["content"] == "hello"
    assert model.duration_ms == 1000.0
    assert tool.status == "failed"
    assert tool.attempts == 2
    assert tool.error == {"type": "PermanentError", "message": "nope"}
    assert trace.model_calls() == [model]
    assert trace.tool_calls() == [tool]
    assert trace.trajectory() == ["qualify/model:triage", "qualify/tool:lookup"]


def test_visit_views_and_usage() -> None:
    trace = make_trace()
    (visit,) = trace.visits()
    assert visit.node == "qualify"
    assert visit.kind == "agent"
    assert visit.status == "completed"
    assert visit.update == {"score": 5}
    usage = trace.usage()
    assert usage.tokens == 15
    assert usage.cost_usd == 0.01
    assert usage.model_calls == 1
    assert usage.tool_calls == 1
    assert trace.node_path() == ["qualify"]
    assert len(trace.custom_events("note")) == 1
    assert trace.custom_events("other") == []


def test_visits_are_in_canonical_order_whatever_the_journal_order() -> None:
    base = make_trace()
    events = list(base.events)

    def started(visit: str, node: str, superstep: int) -> JournalEvent:
        return JournalEvent(
            run_id="run_1",
            seq=len(events) + 1,
            ts=200.0 + len(events),
            type=EventType.NODE_STARTED.value,
            visit=visit,
            payload={"node": node, "kind": "function", "superstep": superstep},
        )

    # Parallel visits of superstep 1 reach the journal out of order, and a subgraph's inner
    # visit is journaled before its sibling.
    for visit, node in (("1.2:work", "work"), ("1.0:work", "work"), ("1.0:work/0.0:inner", "inner")):
        events.append(started(visit, node, 1))
    events.append(started("1.1:work", "work", 1))
    trace = Trace(run=base.run, events=events)

    assert [view.visit for view in trace.visits()] == [
        "0.0:qualify",
        "1.0:work",
        "1.0:work/0.0:inner",
        "1.1:work",
        "1.2:work",
    ]
    assert trace.node_path() == ["qualify", "work", "inner", "work", "work"]


def test_json_round_trip_and_fingerprint() -> None:
    trace = make_trace()
    again = Trace.from_json(trace.to_json())
    assert again == trace
    assert again.fingerprint() == trace.fingerprint()
    # ids and timestamps do not matter, results do
    assert make_trace("run_2").fingerprint() == trace.fingerprint()
    assert make_trace(model_output="different").fingerprint() != trace.fingerprint()


def test_first_divergence() -> None:
    base = make_trace()
    assert base.first_divergence(make_trace("run_2")) is None
    changed = base.first_divergence(make_trace(model_output="different"))
    assert changed is not None
    assert (changed.index, changed.reason) == (0, "output")
    assert base.first_divergence(make_trace(model_output="different"), compare_outputs=False) is None
    longer = base.first_divergence(make_trace(extra_call=True))
    assert longer is not None
    assert (longer.index, longer.reason) == (2, "missing_left")
    assert "extra" in longer.describe()


def test_runs_are_compared_by_what_was_answered_and_written_not_by_what_it_took() -> None:
    def call(kind: str, output: Any) -> CallView:
        return CallView(ordinal=0, visit="0.0:n", node="n", call=1, kind=kind, name="x", output=output)

    answer = {"content": "hello", "tool_calls": [{"id": "c1", "name": "find", "arguments": {"q": "a"}}]}
    measured = {"latency_ms": 12.5, "cost_usd": 0.01, "model": "small", "route": {"attempts": [1]}}
    again = {
        "content": "hello",
        "tool_calls": [{"id": "c9", "name": "find", "arguments": {"q": "a"}}],
        "latency_ms": 480.0,
        "cost_usd": 0.02,
        "model": "large",
    }
    assert call("model", {**answer, **measured}).result == call("model", again).result
    assert call("model", {**answer, "content": "bye"}).result != call("model", again).result
    other_arguments = {
        "content": "hello",
        "tool_calls": [{"id": "c1", "name": "find", "arguments": {"q": "b"}}],
    }
    assert call("model", other_arguments).result != call("model", again).result

    change = {"connector": "crm", "object_type": "Lead", "record_id": "L1", "operation": "update"}
    written = {
        "action_id": "act_1",
        "action": "lead.set_rating",
        "status": "succeeded",
        "reasons": [],
        "diff": {
            **change,
            "record_version": "1",
            "changes": [{"field": "Rating", "before": None, "after": "hot"}],
        },
        "receipt": {"version": "2", "written_at": 10.0},
        "attempts": 1,
    }
    in_another_run = {
        **written,
        "action_id": "act_2",
        "receipt": {"version": "9", "written_at": 99.0},
        "attempts": 2,
    }
    assert call("action", written).result == call("action", in_another_run).result
    assert call("action", {**written, "status": "denied"}).result != call("action", in_another_run).result
    cold = {**written, "diff": {**change, "changes": [{"field": "Rating", "before": None, "after": "cold"}]}}
    assert call("action", cold).result != call("action", in_another_run).result
    # A write that a person had to approve is not the same as one the policy let through.
    approved = {**written, "decision": {"effect": "require_approval"}, "approval_id": "apr_1"}
    assert call("action", approved).result != call("action", written).result
    assert call("action", approved).result == call("action", {**approved, "approval_id": "apr_2"}).result

    # Every other call counts as a whole, and so does a result that is not a table.
    assert call("tool", {"latency_ms": 1}).result == {"latency_ms": 1}
    assert call("model", "plain text").result == "plain text"


def test_redacted_copy_masks_secrets() -> None:
    trace = make_trace()
    safe = trace.redacted(Redactor())
    assert safe.run.input["password"] == "[REDACTED]"
    assert safe.calls()[0].input["api_key"] == "[REDACTED]"
    assert trace.run.input["password"] == "hunter2"


def test_a_redacted_copy_masks_every_part_of_the_header() -> None:
    trace = make_trace()
    secret = "Bearer abcdefghijklmnopqrstuvwxyz"
    trace.run = trace.run.model_copy(
        update={
            "error": {"type": "HTTPError", "message": f"401 for {secret}"},
            "tags": {"note": secret, "token": "t0ps3cret"},
            "pins": {"config": {"api_key": "k3y"}},
            "idempotency_key": f"webhook {secret}",
            "principal": Principal(id="u1", attributes={"session": secret, "region": "emea"}),
        }
    )

    safe = trace.redacted()

    text = safe.to_json()
    assert not [word for word in ("abcdefghij", "t0ps3cret", "k3y") if word in text]
    assert safe.run.principal.id == "u1"
    assert safe.run.principal.attributes["region"] == "emea"
    assert safe.run.error is not None and safe.run.error["type"] == "HTTPError"
    assert secret in trace.to_json()  # the trace itself is not changed


def test_otlp_export_follows_genai_conventions() -> None:
    otlp = make_trace().to_otlp(service_name="svc")
    resource = otlp["resourceSpans"][0]
    assert resource["resource"]["attributes"][0]["value"]["stringValue"] == "svc"
    spans = resource["scopeSpans"][0]["spans"]
    by_name = {span["name"]: span for span in spans}
    assert set(by_name) == {
        "invoke_workflow wf",
        "invoke_agent qualify",
        "chat small-1",
        "execute_tool lookup",
    }

    def attrs(span: dict[str, Any]) -> dict[str, Any]:
        return {a["key"]: next(iter(a["value"].values())) for a in span["attributes"]}

    chat = attrs(by_name["chat small-1"])
    assert chat["gen_ai.operation.name"] == "chat"
    assert chat["gen_ai.provider.name"] == "acme"
    assert chat["gen_ai.response.model"] == "small-1"
    assert chat["gen_ai.usage.input_tokens"] == "10"
    assert chat["gen_ai.usage.output_tokens"] == "5"
    assert chat["gen_ai.prompt.name"] == "qualifier"
    tool = attrs(by_name["execute_tool lookup"])
    assert tool["gen_ai.tool.name"] == "lookup"
    assert by_name["execute_tool lookup"]["status"]["code"] == 2
    root = by_name["invoke_workflow wf"]
    assert "parentSpanId" not in root
    assert by_name["invoke_agent qualify"]["parentSpanId"] == root["spanId"]
    assert by_name["chat small-1"]["parentSpanId"] == by_name["invoke_agent qualify"]["spanId"]
    assert len(root["traceId"]) == 32
    assert len(root["spanId"]) == 16
    assert int(root["endTimeUnixNano"]) >= int(root["startTimeUnixNano"])
