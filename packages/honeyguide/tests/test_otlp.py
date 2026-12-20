"""Traces to an OpenTelemetry collector: what is sent, retries, refusals, and the variables.

The collector is an httpx mock transport, and every part of the application shares one fake
clock, so retries come due when the test moves the clock on.
"""

from __future__ import annotations

import gzip
import hashlib
import json
import logging
import os
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any

import httpx
import pytest

from honeyguide.core import Scope
from honeyguide.core.clock import FakeClock
from honeyguide.core.errors import ConfigurationError
from honeyguide.core.testing import PG_DSN_ENV, open_test_database
from honeyguide.core.trace import Trace
from honeyguide.server import Delivery, OtlpExporter, Target, Webhook, WebhookDispatcher
from lead_assignment.app import App, build_app
from lead_assignment.data import seed

ENDPOINT = "https://collector.example.test/v1/traces"
WORKFLOW = "lead-assignment"
SCOPE = Scope.system("acme", "lead-router")


class Collector:
    """Records the requests it gets and answers with the responses it is given, then 200."""

    def __init__(self, *answers: int | httpx.Response) -> None:
        self.answers = list(answers)
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        answer = self.answers.pop(0) if self.answers else 200
        return answer if isinstance(answer, httpx.Response) else httpx.Response(answer)

    def payloads(self) -> list[dict[str, Any]]:
        bodies = []
        for request in self.requests:
            content = request.content
            if request.headers.get("content-encoding") == "gzip":
                content = gzip.decompress(content)
            bodies.append(json.loads(content))
        return bodies

    def spans(self) -> list[dict[str, Any]]:
        return [
            span
            for payload in self.payloads()
            for resource in payload["resourceSpans"]
            for scope in resource["scopeSpans"]
            for span in scope["spans"]
        ]


def _databases() -> list[Any]:
    marks = [pytest.mark.postgres]
    if not os.environ.get(PG_DSN_ENV):
        marks.append(pytest.mark.skip(reason=f"{PG_DSN_ENV} is not set"))
    return [pytest.param("sqlite", id="sqlite"), pytest.param("postgres", id="postgres", marks=marks)]


@pytest.fixture(params=_databases())
async def app(request: pytest.FixtureRequest) -> AsyncIterator[App]:
    db, cleanup = await open_test_database(request.param)
    built = await build_app(db, clock=FakeClock())
    await seed(built.crm, built.memory, "acme")
    try:
        yield built
    finally:
        if built.router is not None:
            await built.router.aclose()
        await cleanup()


Make = Callable[..., Awaitable[WebhookDispatcher]]


@pytest.fixture
async def dispatcher(app: App) -> AsyncIterator[Make]:
    made: list[WebhookDispatcher] = []

    async def make(collector: Collector, *targets: Target, **options: Any) -> WebhookDispatcher:
        client = httpx.AsyncClient(transport=httpx.MockTransport(collector))
        sender = WebhookDispatcher(
            app.runtime.db,
            list(targets) or [OtlpExporter(ENDPOINT)],
            clock=app.runtime.clock,
            client=client,
            **options,
        )
        made.append(sender)
        await sender.migrate()
        return sender

    yield make
    for sender in made:
        await sender.aclose()


async def run_lead(app: App, lead_id: str) -> str:
    record = await app.runtime.run(WORKFLOW, {"lead_id": lead_id}, scope=SCOPE)
    return record.run_id


def advance(app: App, seconds: float) -> None:
    clock: FakeClock = app.runtime.clock  # type: ignore[assignment]
    clock.advance(seconds)


async def test_the_trace_of_a_run_that_ends_goes_to_the_collector(app: App, dispatcher: Make) -> None:
    collector = Collector()
    exporter = OtlpExporter(
        ENDPOINT,
        headers={"x-api-key": "collector-key"},
        service_name="lead-router",
        resource={"deployment.environment.name": "test"},
    )
    sender = await dispatcher(collector, exporter)
    await run_lead(app, "L-1001")
    await sender.tick()
    assert collector.requests == [], "what ended before the first round is not sent"

    advance(app, 1)
    run_id = await run_lead(app, "L-1002")
    tick = await sender.tick()
    assert (tick.found, tick.queued, tick.delivered) == (1, 1, 1)
    (request,) = collector.requests
    assert (request.method, str(request.url)) == ("POST", ENDPOINT)
    assert request.headers["content-type"] == "application/json"
    assert request.headers["x-api-key"] == "collector-key"
    (payload,) = collector.payloads()
    (resource,) = payload["resourceSpans"]
    attributes = {item["key"]: item["value"]["stringValue"] for item in resource["resource"]["attributes"]}
    assert attributes == {"service.name": "lead-router", "deployment.environment.name": "test"}

    spans = collector.spans()
    stored = await app.runtime.store.get_run(run_id)
    expected = Trace(run=stored.record, events=await app.runtime.store.load_events(run_id)).spans()
    assert len(spans) == len(expected) > 2
    assert {span["traceId"] for span in spans} == {hashlib.sha256(run_id.encode()).hexdigest()[:32]}
    assert all(len(span["spanId"]) == 16 for span in spans)
    (root,) = [span for span in spans if "parentSpanId" not in span]
    assert {span["parentSpanId"] for span in spans if span is not root} <= {span["spanId"] for span in spans}
    names = {item["key"] for span in spans for item in span["attributes"]}
    assert "gen_ai.usage.input_tokens" in names
    # Names, times, models and counts, but nothing the lead said or the models answered.
    assert "L-1002" not in request.content.decode()

    assert (await sender.tick()).delivered == 0, "each run is sent once"
    assert len(collector.requests) == 1


async def test_a_collector_that_is_down_gets_the_trace_when_it_is_back(app: App, dispatcher: Make) -> None:
    collector = Collector(503, 429)
    sender = await dispatcher(collector, retry_schedule=[10], max_attempts=5)
    await sender.tick()
    advance(app, 1)
    await run_lead(app, "L-1001")

    assert (await sender.tick()).retrying == 1
    advance(app, 10)
    assert (await sender.tick()).retrying == 1
    advance(app, 10)
    assert (await sender.tick()).delivered == 1
    assert len(collector.requests) == 3
    (delivery,) = await sender.deliveries()
    assert (delivery["status"], delivery["attempts"], delivery["last_status"]) == ("delivered", 3, 200)


async def test_a_collector_that_refuses_a_trace_is_not_asked_again(app: App, dispatcher: Make) -> None:
    collector = Collector(httpx.Response(400, text="bad span"))
    sender = await dispatcher(collector, retry_schedule=[1], max_attempts=5)
    await sender.tick()
    advance(app, 1)
    await run_lead(app, "L-1001")

    assert (await sender.tick()).failed == 1
    advance(app, 60)
    assert (await sender.tick()).failed == 0
    assert len(collector.requests) == 1
    (delivery,) = await sender.deliveries(status="failed")
    assert (delivery["attempts"], delivery["last_status"]) == (1, 400)
    assert delivery["last_error"] == "the collector refused the trace with 400: bad span"


async def test_a_trace_the_collector_took_in_part_is_not_sent_again(
    app: App, dispatcher: Make, caplog: pytest.LogCaptureFixture
) -> None:
    partial = {"partialSuccess": {"rejectedSpans": "2", "errorMessage": "spans too old"}}
    collector = Collector(httpx.Response(200, json=partial))
    sender = await dispatcher(collector)
    await sender.tick()
    advance(app, 1)
    run_id = await run_lead(app, "L-1001")

    with caplog.at_level(logging.WARNING, logger="honeyguide.server.otlp"):
        assert (await sender.tick()).delivered == 1
    assert f"the collector rejected 2 spans of run {run_id}: spans too old" in caplog.text
    advance(app, 600)
    assert (await sender.tick()).delivered == 0
    assert len(collector.requests) == 1


async def test_a_long_trace_goes_in_several_compressed_requests(app: App, dispatcher: Make) -> None:
    collector = Collector()
    sender = await dispatcher(collector, OtlpExporter(ENDPOINT, compression="gzip", max_spans=2))
    await sender.tick()
    advance(app, 1)
    run_id = await run_lead(app, "L-1001")

    assert (await sender.tick()).delivered == 1
    stored = await app.runtime.store.get_run(run_id)
    expected = Trace(run=stored.record, events=await app.runtime.store.load_events(run_id)).spans()
    assert len(collector.requests) == (len(expected) + 1) // 2 > 1
    assert all(request.headers["content-encoding"] == "gzip" for request in collector.requests)
    assert all(
        len(payload["resourceSpans"][0]["scopeSpans"][0]["spans"]) <= 2 for payload in collector.payloads()
    )
    assert sorted(span["spanId"] for span in collector.spans()) == sorted(span.span_id for span in expected)


async def test_a_run_pruned_before_its_trace_was_sent_counts_as_sent(app: App) -> None:
    collector = Collector()
    async with httpx.AsyncClient(transport=httpx.MockTransport(collector)) as client:
        delivery = Delivery(
            event_id="evt_gone",
            type="run.completed",
            body={"id": "evt_gone", "type": "run.completed", "data": {"run_id": "run_pruned_long_ago"}},
            attempt=1,
            db=app.runtime.db,
            clock=app.runtime.clock,
            client=client,
        )
        assert await OtlpExporter(ENDPOINT).deliver(delivery) == (200, None)
    assert collector.requests == []


async def test_traces_go_only_for_runs_and_the_tenants_asked_for(app: App, dispatcher: Make) -> None:
    exporter = OtlpExporter(ENDPOINT, tenants=["globex"])
    assert exporter.wants("run.completed", "globex")
    assert not exporter.wants("run.completed", "acme")
    assert not exporter.wants("approval.requested", "globex")
    collector = Collector()
    sender = await dispatcher(collector, exporter)
    await sender.tick()
    advance(app, 1)
    await run_lead(app, "L-1001")
    assert (await sender.tick()).queued == 0
    assert collector.requests == []


async def test_dispatchers_with_other_targets_miss_nothing_for_each_other(app: App, dispatcher: Make) -> None:
    # An API service sends webhooks, a worker sends traces, from one database. Each target
    # keeps its own place, so one dispatcher moving on does not skip runs for the other.
    hooks, traces = Collector(), Collector()
    api = await dispatcher(
        hooks, Webhook("https://hooks.example.test/in", secret="webhook-secret-0123456789")
    )
    worker = await dispatcher(traces, OtlpExporter(ENDPOINT))
    await api.tick()
    await worker.tick()

    advance(app, 1)
    first = await run_lead(app, "L-1001")
    await api.tick()
    advance(app, 30)  # longer than the look back
    second = await run_lead(app, "L-1002")
    await api.tick()
    assert len(hooks.requests) == 2

    assert (await worker.tick()).delivered == 2
    sent = {span["traceId"] for span in traces.spans()}
    assert sent == {hashlib.sha256(run_id.encode()).hexdigest()[:32] for run_id in (first, second)}

    # A target added later starts from its first round, without moving the others.
    added = Collector()
    both = await dispatcher(
        added,
        Webhook("https://hooks.example.test/in", secret="webhook-secret-0123456789"),
        OtlpExporter(ENDPOINT, name="second-collector"),
    )
    advance(app, 1)
    third = await run_lead(app, "L-1005")
    assert (await both.tick()).queued == 1, "the webhook gets the new run; the new collector starts now"
    assert json.loads(added.requests[0].content)["data"]["run_id"] == third
    advance(app, 1)
    fourth = await run_lead(app, "L-1003")
    await both.tick()
    assert len(added.requests) == 3, "now both get it"
    assert fourth in {json.loads(r.content).get("data", {}).get("run_id") for r in added.requests}


def test_the_standard_variables_configure_the_exporter() -> None:
    assert OtlpExporter.from_environment({}) is None
    assert OtlpExporter.from_environment({"OTEL_SERVICE_NAME": "x"}) is None

    base = OtlpExporter.from_environment({"OTEL_EXPORTER_OTLP_ENDPOINT": "http://collector:4318/"})
    assert base is not None
    assert (base.endpoint, base.headers, base.service_name, base.compression) == (
        "http://collector:4318/v1/traces",
        {},
        "honeyguide",
        "none",
    )

    full = OtlpExporter.from_environment(
        {
            "OTEL_EXPORTER_OTLP_ENDPOINT": "http://ignored:4318",
            "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT": "https://otel.example.com/custom/traces",
            "OTEL_EXPORTER_OTLP_HEADERS": "x-ignored=1",
            "OTEL_EXPORTER_OTLP_TRACES_HEADERS": "X-Api-Key=abc%3D%3D, x-team = core ,",
            "OTEL_EXPORTER_OTLP_COMPRESSION": "gzip",
            "OTEL_EXPORTER_OTLP_PROTOCOL": "http/json",
            "OTEL_RESOURCE_ATTRIBUTES": "service.name=from-resource,deployment.environment.name=prod%20eu",
        }
    )
    assert full is not None
    assert full.endpoint == "https://otel.example.com/custom/traces"
    assert full.headers == {"x-api-key": "abc==", "x-team": "core"}
    assert full.compression == "gzip"
    assert full.service_name == "from-resource"
    assert full.resource == {"deployment.environment.name": "prod eu"}
    assert "abc==" not in repr(full), "headers can hold keys"

    named = OtlpExporter.from_environment(
        {
            "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT": "https://otel.example.com",
            "OTEL_SERVICE_NAME": "lead-router",
            "OTEL_RESOURCE_ATTRIBUTES": "service.name=other",
        }
    )
    assert named is not None
    assert (named.endpoint, named.service_name) == ("https://otel.example.com/", "lead-router")

    off = {"OTEL_EXPORTER_OTLP_ENDPOINT": "http://collector:4318", "OTEL_SDK_DISABLED": "TRUE"}
    assert OtlpExporter.from_environment(off) is None


@pytest.mark.parametrize(
    ("variables", "message"),
    [
        ({"OTEL_EXPORTER_OTLP_PROTOCOL": "grpc"}, "not gRPC"),
        ({"OTEL_EXPORTER_OTLP_TRACES_COMPRESSION": "deflate"}, "'none' or 'gzip'"),
        ({"OTEL_EXPORTER_OTLP_HEADERS": "x-api-key"}, "header must be key=value"),
        ({"OTEL_RESOURCE_ATTRIBUTES": "=prod"}, "resource attribute must be key=value"),
        ({"OTEL_EXPORTER_OTLP_ENDPOINT": "collector:4318"}, "http or https URL"),
    ],
)
def test_wrong_variables_are_reported(variables: dict[str, str], message: str) -> None:
    environment = {"OTEL_EXPORTER_OTLP_ENDPOINT": "http://collector:4318", **variables}
    with pytest.raises(ConfigurationError, match=message):
        OtlpExporter.from_environment(environment)
