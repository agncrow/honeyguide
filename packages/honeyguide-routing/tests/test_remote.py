"""The gateway as a service: the HTTP application and the client that talks to it."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from typing import Any

import httpx
import pytest

from honeyguide.core.errors import (
    BudgetExceededError,
    ConfigurationError,
    PermanentError,
    RateLimitedError,
    TransientError,
)
from honeyguide.core.llm import (
    CallContext,
    EmbeddingRequest,
    EmbeddingResponse,
    Message,
    ModelDelta,
    ModelGateway,
    ModelRequest,
    ModelResponse,
    RouteAttempt,
    TokenUsage,
)
from honeyguide.core.scope import Scope
from honeyguide.routing import (
    AllModelsFailedError,
    CallOverBudgetError,
    InvalidOutputError,
    ModelsRateLimitedError,
    ModelsUnavailableError,
    NoRouteError,
    ProviderAccessError,
    RemoteGateway,
    StreamInterruptedError,
    gateway_app,
)
from honeyguide.routing.remote import error_from_wire, error_to_wire
from honeyguide.routing.testing import mock_router

SCOPE = Scope.system("tenant-a")
ASK = ModelRequest(messages=[Message.user("Is the invoice paid?")], task_type="billing")
KEY = "secret-key"
ATTEMPTS = [
    RouteAttempt(model="small", provider="mock", outcome="rate_limited", error="slow down", latency_ms=3.0),
    RouteAttempt(model="large", provider="mock", outcome="circuit_open"),
]


class Recorder:
    """A gateway that records what it was asked and answers or fails as told."""

    def __init__(self, error: BaseException | None = None, pieces: list[ModelDelta] | None = None) -> None:
        self.error = error
        self.pieces = pieces
        self.fail_after: int | None = None
        self.calls: list[tuple[Any, Scope, CallContext | None]] = []

    async def complete(
        self, request: ModelRequest, *, scope: Scope, context: CallContext | None = None
    ) -> ModelResponse:
        self.calls.append((request, scope, context))
        if self.error is not None:
            raise self.error
        return ModelResponse(content="yes", model="small", provider="mock")

    async def stream(
        self, request: ModelRequest, *, scope: Scope, context: CallContext | None = None
    ) -> AsyncIterator[ModelDelta]:
        self.calls.append((request, scope, context))
        if self.error is not None and self.fail_after is None:
            raise self.error
        for index, piece in enumerate(self.pieces or []):
            if self.fail_after == index and self.error is not None:
                raise self.error
            yield piece

    async def embed(
        self, request: EmbeddingRequest, *, scope: Scope, context: CallContext | None = None
    ) -> EmbeddingResponse:
        self.calls.append((request, scope, context))
        if self.error is not None:
            raise self.error
        return EmbeddingResponse(vectors=[[0.0, 1.0]], model="embedder")


def connect(gateway: Any, *, key: str | None = KEY, **app_settings: Any) -> RemoteGateway:
    """A client wired straight to the application, with no network in between."""
    app_settings.setdefault("api_keys", [KEY])
    app = gateway_app(gateway, **app_settings)
    client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app))
    return RemoteGateway("http://gateway.test", api_key=key, client=client)


def raw(gateway: Any, **app_settings: Any) -> httpx.AsyncClient:
    app_settings.setdefault("api_keys", [KEY])
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=gateway_app(gateway, **app_settings)),
        base_url="http://gateway.test",
        headers={"Authorization": f"Bearer {KEY}"},
    )


def body(request: Any = ASK) -> dict[str, Any]:
    return {"request": request.model_dump(mode="json"), "scope": SCOPE.model_dump(mode="json")}


# -- the three calls ----------------------------------------------------------------------------


async def test_a_call_through_the_service_gives_the_same_answer_as_the_router() -> None:
    router, provider = mock_router(["small", {"id": "large", "tier": 2, "quality": 0.9}])
    provider.fail("large", TransientError("down"), times=1)
    provider.reply("small", "Yes, on Monday.")
    remote = connect(router)
    response = await remote.complete(ASK, scope=SCOPE)
    assert response.content == "Yes, on Monday."
    assert (response.model, response.provider) == ("small", "mock")
    assert [(a.model, a.outcome) for a in response.route.attempts] == [("large", "error"), ("small", "ok")]
    assert response.usage.total > 0
    assert isinstance(remote, ModelGateway)
    assert isinstance(router, ModelGateway)


async def test_the_request_the_scope_and_the_context_arrive_unchanged() -> None:
    recorder = Recorder()
    remote = connect(recorder)
    request = ModelRequest(
        messages=[Message.system("Be brief."), Message.user("Hello")],
        task_type="billing",
        model="large",
        max_tokens=50,
        response_schema={"type": "object"},
        metadata={"ticket": "T-1"},
    )
    scope = SCOPE.for_account("acct-9")
    context = CallContext(
        run_id="run-1", workflow="support", node="draft", pinned_models={"billing": "large"}
    )
    await remote.complete(request, scope=scope, context=context)
    await remote.complete(request, scope=scope)
    assert recorder.calls[0] == (request, scope, context)
    assert recorder.calls[1] == (request, scope, None)


async def test_embeddings_go_through_the_service() -> None:
    router, _ = mock_router([{"id": "embedder", "kind": "embedding", "dimensions": 8}])
    remote = connect(router)
    request = EmbeddingRequest(inputs=["first", "second"])
    served = await remote.embed(request, scope=SCOPE)
    direct = await router.embed(request, scope=SCOPE)
    assert served.vectors == direct.vectors
    assert (served.model, served.provider) == ("embedder", "mock")
    assert [len(vector) for vector in served.vectors] == [8, 8]
    assert served.usage == direct.usage


async def test_a_stream_arrives_piece_by_piece_and_ends_with_the_whole_response() -> None:
    router, provider = mock_router(["small"])
    provider.reply("small", "Yes, the invoice was paid on Monday.")
    remote = connect(router)
    served = [delta async for delta in remote.stream(ASK, scope=SCOPE)]
    provider.reply("small", "Yes, the invoice was paid on Monday.")
    direct = [delta async for delta in router.stream(ASK, scope=SCOPE)]
    assert len(served) > 2
    assert [delta.content for delta in served] == [delta.content for delta in direct]
    assert served[-1].done
    assert served[-1].response is not None
    assert served[-1].response.content == "Yes, the invoice was paid on Monday."
    assert served[-1].response.usage == direct[-1].response.usage  # type: ignore[union-attr]


# -- errors -------------------------------------------------------------------------------------

ERRORS: list[tuple[BaseException, int]] = [
    (NoRouteError("no model may serve this", filtered={"small": "not allowed for tenant-a"}), 422),
    (BudgetExceededError("cost_usd", used=5.0, allowed=5.0, scope="tenant"), 402),
    (CallOverBudgetError("tokens", used=580, allowed=600, scope="workflow"), 402),
    (ModelsRateLimitedError(ATTEMPTS, retry_after=12.0), 429),
    (ModelsUnavailableError(ATTEMPTS, retry_after=3.5), 503),
    (ModelsUnavailableError(ATTEMPTS), 503),
    (AllModelsFailedError(ATTEMPTS), 502),
    (InvalidOutputError("small", ["label: required"], ATTEMPTS), 422),
    (StreamInterruptedError("the stream broke"), 502),
    (RateLimitedError("slow down", retry_after=2.0, resource="crm"), 429),
    (ConfigurationError("no provider named x"), 500),
    (PermanentError("the request is too large"), 400),
    (TransientError("try again"), 503),
    (TimeoutError("the model took too long"), 504),
]


@pytest.mark.parametrize(("error", "status"), ERRORS, ids=lambda value: type(value).__name__)
async def test_an_error_comes_out_of_the_client_as_it_went_into_the_service(
    error: BaseException, status: int
) -> None:
    assert error_to_wire(error)[0] == status
    remote = connect(Recorder(error))
    with pytest.raises(type(error)) as raised:
        await remote.complete(ASK, scope=SCOPE)
    arrived = raised.value
    assert type(arrived) is type(error)
    assert str(arrived) == str(error)
    for name in ("filtered", "reason", "limit", "used", "allowed", "scope", "retry_after", "attempts",
                 "model", "errors", "resource"):  # fmt: skip
        assert getattr(arrived, name, None) == getattr(error, name, None), name

    with pytest.raises(type(error)):
        await remote.embed(EmbeddingRequest(inputs=["x"]), scope=SCOPE)
    with pytest.raises(type(error)):
        _ = [delta async for delta in remote.stream(ASK, scope=SCOPE)]


async def test_a_rate_limit_also_travels_as_a_retry_after_header() -> None:
    async with raw(Recorder(ModelsRateLimitedError(ATTEMPTS, retry_after=11.6))) as client:
        response = await client.post("/v1/complete", json=body())
    assert response.status_code == 429
    assert response.headers["retry-after"] == "12"
    assert response.json()["error"]["type"] == "rate_limited"
    assert response.json()["error"]["attempts"][0]["model"] == "small"


async def test_an_unexpected_failure_does_not_leak_its_details(caplog: pytest.LogCaptureFixture) -> None:
    remote = connect(Recorder(RuntimeError("password=hunter2")))
    with pytest.raises(TransientError) as raised:
        await remote.complete(ASK, scope=SCOPE)
    assert str(raised.value) == "the gateway failed: RuntimeError"
    assert "hunter2" in caplog.text, "the service's own log has the details"


def test_errors_from_a_service_that_does_not_speak_the_protocol_are_classified_by_status() -> None:
    assert isinstance(error_from_wire(401, None), ProviderAccessError)
    assert isinstance(error_from_wire(403, {"error": "nope"}), ProviderAccessError)
    assert isinstance(error_from_wire(429, {"error": {"retry_after": 4}}), RateLimitedError)
    assert error_from_wire(429, {"error": {"retry_after": 4}}).retry_after == 4  # type: ignore[attr-defined]
    assert isinstance(error_from_wire(502, "<html>bad gateway</html>"), TransientError)
    assert isinstance(error_from_wire(408, None), TransientError)
    wrong = error_from_wire(404, None)
    assert type(wrong) is PermanentError
    assert str(wrong) == "the gateway answered with HTTP 404"


# -- who may call -------------------------------------------------------------------------------


async def test_a_call_needs_one_of_the_keys() -> None:
    recorder = Recorder()
    for key in (None, "wrong", KEY + "x", ""):
        with pytest.raises(ProviderAccessError, match="a valid bearer token is required"):
            await connect(recorder, key=key).complete(ASK, scope=SCOPE)
    assert recorder.calls == []
    await connect(recorder, key="second", api_keys=[KEY, "second"]).complete(ASK, scope=SCOPE)
    assert len(recorder.calls) == 1

    async with raw(recorder) as client:
        basic = await client.post("/v1/complete", json=body(), headers={"Authorization": "Basic abc"})
        lower = await client.post("/v1/complete", json=body(), headers={"Authorization": f"bearer {KEY}"})
    assert basic.status_code == 401
    assert basic.json() == {"error": {"type": "unauthorized", "message": "a valid bearer token is required"}}
    assert lower.status_code == 200


def test_the_service_does_not_start_without_keys_unless_told_to() -> None:
    with pytest.raises(ConfigurationError, match="needs at least one API key"):
        gateway_app(Recorder())
    with pytest.raises(ConfigurationError, match="needs at least one API key"):
        gateway_app(Recorder(), api_keys=[""])


async def test_an_open_service_serves_anyone() -> None:
    recorder = Recorder()
    remote = connect(recorder, key=None, api_keys=[], allow_anonymous=True)
    assert (await remote.complete(ASK, scope=SCOPE)).content == "yes"
    assert await remote.health() == {"status": "ok"}


async def test_the_key_can_come_from_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TEST_GATEWAY_KEY", KEY)
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"content": "ok"})

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    remote = RemoteGateway(
        "http://gateway.test/", api_key_env="TEST_GATEWAY_KEY", headers={"X-Team": "billing"}, client=client
    )
    assert (await remote.complete(ASK, scope=SCOPE)).content == "ok"
    assert str(seen[0].url) == "http://gateway.test/v1/complete"
    assert seen[0].headers["authorization"] == f"Bearer {KEY}"
    assert seen[0].headers["x-team"] == "billing"
    sent = json.loads(seen[0].content)
    assert sent["scope"]["tenant_id"] == "tenant-a"
    assert sent["context"] is None
    assert sent["request"] == {
        "messages": [{"role": "user", "content": "Is the invoice paid?"}],
        "task_type": "billing",
    }

    monkeypatch.delenv("TEST_GATEWAY_KEY")
    with pytest.raises(ConfigurationError, match="TEST_GATEWAY_KEY is not set"):
        RemoteGateway("http://gateway.test", api_key_env="TEST_GATEWAY_KEY")
    await remote.aclose()
    await RemoteGateway("http://gateway.test").aclose()


# -- health -------------------------------------------------------------------------------------


async def test_health_gives_details_only_to_callers_with_a_key() -> None:
    router, provider = mock_router(["small"])
    assert await connect(router).health() == {"status": "ok", "providers": {"mock": None}}
    assert await connect(router, key=None).health() == {"status": "ok"}
    assert await connect(router, key="wrong").health() == {"status": "ok"}
    provider.set_healthy(False)
    report = await connect(router).health()
    assert report["status"] == "degraded"
    assert isinstance(report["providers"]["mock"], str)
    assert await connect(router, key=None).health() == {"status": "ok"}
    # a gateway without a health check of its own is just reported as up
    assert await connect(Recorder()).health() == {"status": "ok"}


@pytest.mark.parametrize("path", ["/v1/complete", "/v1/stream", "/v1/embed"])
async def test_a_caller_that_hangs_up_stops_the_model(path: str) -> None:
    """The model went on writing an answer that was paid for and that nobody read."""
    started, stopped = asyncio.Event(), asyncio.Event()

    class Slow(Recorder):
        async def _work(self) -> None:
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                stopped.set()

        async def complete(self, *args: Any, **kwargs: Any) -> ModelResponse:
            await self._work()
            return ModelResponse()

        async def stream(self, *args: Any, **kwargs: Any) -> AsyncIterator[ModelDelta]:
            yield ModelDelta(content="Yes")
            await self._work()

        async def embed(self, *args: Any, **kwargs: Any) -> EmbeddingResponse:
            await self._work()
            return EmbeddingResponse(vectors=[])

    hung_up = asyncio.Event()
    request = EmbeddingRequest(inputs=["x"]) if path == "/v1/embed" else ASK
    messages = [{"type": "http.request", "body": json.dumps(body(request)).encode(), "more_body": False}]

    async def receive() -> dict[str, Any]:
        if messages:
            return messages.pop()
        await hung_up.wait()
        return {"type": "http.disconnect"}

    sent: list[Any] = []

    async def send(message: Any) -> None:
        sent.append(message)

    app = gateway_app(Slow(), allow_anonymous=True)
    scope = {"type": "http", "method": "POST", "path": path, "headers": []}
    call = asyncio.create_task(app(scope, receive, send))
    async with asyncio.timeout(5):
        await started.wait()
        hung_up.set()
        await call
        await stopped.wait()
    assert not any(message.get("more_body") is False for message in sent)


async def test_a_server_that_does_not_say_whether_the_caller_is_there_still_gets_its_answer() -> None:
    messages = [{"type": "http.request", "body": json.dumps(body()).encode()}]

    async def receive() -> dict[str, Any]:
        return messages.pop()  # an error from the second call on

    sent: list[Any] = []

    async def send(message: Any) -> None:
        sent.append(message)

    app = gateway_app(Recorder(), allow_anonymous=True)
    await app({"type": "http", "method": "POST", "path": "/v1/complete", "headers": []}, receive, send)
    assert json.loads(sent[-1]["body"])["content"] == "yes"


# -- requests the service turns away -------------------------------------------------------------


async def test_malformed_requests_are_turned_away() -> None:
    recorder = Recorder()
    async with raw(recorder, max_body_bytes=2_000) as client:
        not_json = await client.post("/v1/complete", content=b"{not json")
        empty = await client.post("/v1/complete", content=b"")
        no_scope = await client.post("/v1/complete", json={"request": ASK.model_dump(mode="json")})
        bad_request = await client.post(
            "/v1/complete", json={"request": {"messages": "hello"}, "scope": SCOPE.model_dump(mode="json")}
        )
        bad_scope = await client.post("/v1/embed", json={"request": {"inputs": ["x"]}, "scope": {}})
        too_large = await client.post("/v1/complete", content=b" " * 2_001)
        nowhere = await client.post("/v1/other", json=body())
        wrong_method = await client.get("/v1/complete")
        wrong_health = await client.post("/v1/health")
    assert (not_json.status_code, not_json.json()["error"]["message"]) == (400, "the body is not JSON")
    assert (empty.status_code, no_scope.status_code) == (400, 400)
    assert no_scope.json()["error"]["message"] == "the body needs 'request' and 'scope'"
    assert bad_request.status_code == 400
    assert bad_request.json()["error"]["message"].startswith("the body does not fit the protocol: messages:")
    assert bad_scope.status_code == 400
    assert "tenant_id" in bad_scope.json()["error"]["message"]
    assert too_large.status_code == 413
    assert (nowhere.status_code, nowhere.json()["error"]["type"]) == (404, "not_found")
    assert (wrong_method.status_code, wrong_health.status_code) == (405, 405)
    assert recorder.calls == []

    async with raw(recorder) as client:
        too_deep = await client.post("/v1/complete", content=b"[" * 200_000)
    assert (too_deep.status_code, too_deep.json()["error"]["message"]) == (400, "the body is not JSON")

    remote = connect(recorder, max_body_bytes=50)
    with pytest.raises(PermanentError, match="larger than 50 bytes"):
        await remote.complete(ASK, scope=SCOPE)


async def test_the_application_speaks_the_lifespan_protocol_and_ignores_other_connections() -> None:
    app = gateway_app(Recorder(), api_keys=[KEY])
    incoming = [{"type": "lifespan.startup"}, {"type": "lifespan.shutdown"}]
    sent: list[dict[str, Any]] = []

    async def receive() -> Any:
        return incoming.pop(0)

    async def send(message: Any) -> None:
        sent.append(dict(message))

    await app({"type": "lifespan"}, receive, send)
    assert sent == [{"type": "lifespan.startup.complete"}, {"type": "lifespan.shutdown.complete"}]
    sent.clear()
    await app({"type": "websocket"}, receive, send)
    assert sent == []


# -- streams that go wrong -----------------------------------------------------------------------


async def test_a_stream_that_cannot_start_fails_with_a_proper_status() -> None:
    error = NoRouteError("no model may serve this", filtered={"small": "does not stream"})
    async with raw(Recorder(error)) as client:
        response = await client.post("/v1/stream", json=body())
    assert response.status_code == 422
    assert response.headers["content-type"] == "application/json"
    assert response.json()["error"]["filtered"] == {"small": "does not stream"}

    async with raw(Recorder(pieces=[])) as client:
        response = await client.post("/v1/stream", json=body())
    assert response.status_code == 400
    assert response.json()["error"]["message"] == "the gateway produced an empty stream"


async def test_a_failure_in_the_middle_of_a_stream_arrives_after_the_pieces_before_it() -> None:
    final = ModelDelta(
        done=True, response=ModelResponse(content="Yes, paid.", usage=TokenUsage(output_tokens=3))
    )
    recorder = Recorder(
        StreamInterruptedError("small stopped answering"),
        pieces=[ModelDelta(content="Yes, "), ModelDelta(content="paid."), final],
    )
    recorder.fail_after = 2
    async with raw(recorder) as client:
        response = await client.post("/v1/stream", json=body())
    assert response.status_code == 200
    assert response.headers["content-type"] == "text/event-stream"
    assert response.text == (
        'data: {"content":"Yes, "}\n\n'
        'data: {"content":"paid."}\n\n'
        'event: error\ndata: {"error": {"message": "small stopped answering", "type": "stream_interrupted"}}\n\n'
    )

    got: list[str] = []
    with pytest.raises(StreamInterruptedError, match="small stopped answering"):
        async for delta in connect(recorder).stream(ASK, scope=SCOPE):
            got.append(delta.content)
    assert got == ["Yes, ", "paid."]

    # a bug in the gateway is reported without its details
    recorder.error = RuntimeError("password=hunter2")
    with pytest.raises(TransientError, match="the gateway failed: RuntimeError"):
        _ = [delta async for delta in connect(recorder).stream(ASK, scope=SCOPE)]


async def test_a_stream_that_ends_without_its_last_piece_is_an_interrupted_stream() -> None:
    recorder = Recorder(pieces=[ModelDelta(content="Yes, ")])
    got: list[str] = []
    with pytest.raises(StreamInterruptedError, match="closed the stream before the answer was complete"):
        async for delta in connect(recorder).stream(ASK, scope=SCOPE):
            got.append(delta.content)
    assert got == ["Yes, "]


async def test_characters_that_look_like_line_ends_do_not_break_a_stream() -> None:
    text = "Terms:\u2028 30 days\u2029 net\u0085 \N{EURO SIGN}40"
    recorder = Recorder(
        pieces=[
            ModelDelta(content=text),
            ModelDelta(done=True, response=ModelResponse(content=text, model="m")),
        ]
    )
    deltas = [delta async for delta in connect(recorder).stream(ASK, scope=SCOPE)]
    assert [delta.content for delta in deltas] == [text, ""]

    # The service sends plain ASCII, for clients that split lines as httpx does.
    client = httpx.AsyncClient(
        transport=httpx.ASGITransport(app=gateway_app(recorder, allow_anonymous=True)),
        base_url="http://gateway.test",
    )
    body = {"request": ASK.model_dump(mode="json"), "scope": SCOPE.model_dump(mode="json")}
    async with client.stream("POST", "/v1/stream", json=body) as response:
        lines = [line async for line in response.aiter_lines() if line]
    assert [json.loads(line.removeprefix("data: ")).get("content", "") for line in lines] == [text, ""]

    # Another implementation of the service may not.
    raw = "".join(f"data: {delta.model_dump_json(exclude_defaults=True)}\n\n" for delta in deltas)
    remote = served_by(
        lambda request: httpx.Response(
            200, content=raw.encode(), headers={"content-type": "text/event-stream"}
        )
    )
    assert [delta.content async for delta in remote.stream(ASK, scope=SCOPE)] == [text, ""]


def served_by(handler: Any) -> RemoteGateway:
    return RemoteGateway(
        "http://gateway.test", client=httpx.AsyncClient(transport=httpx.MockTransport(handler))
    )


async def test_answers_that_do_not_fit_the_protocol_are_transient_failures() -> None:
    sse = {"content-type": "text/event-stream"}
    cases = {
        "not JSON": httpx.Response(200, content=b"<html>"),
        "does not fit the protocol": httpx.Response(200, json={"content": 5, "tool_calls": "x"}),
    }
    for text, answer in cases.items():
        remote = served_by(lambda request, answer=answer: answer)
        with pytest.raises(TransientError, match=text):
            await remote.complete(ASK, scope=SCOPE)
        with pytest.raises(TransientError, match=text):
            await remote.embed(EmbeddingRequest(inputs=["x"]), scope=SCOPE)

    broken = served_by(lambda request: httpx.Response(200, content=b"data: {not json}\n\n", headers=sse))
    with pytest.raises(TransientError, match="sent a piece that does not fit the protocol") as raised:
        _ = [delta async for delta in broken.stream(ASK, scope=SCOPE)]
    assert not isinstance(raised.value, StreamInterruptedError)

    late = b'data: {"content": "Yes"}\n\n: keep-alive\n\ndata: {"content": 5}\n\n'
    broken = served_by(lambda request: httpx.Response(200, content=late, headers=sse))
    got: list[str] = []
    with pytest.raises(StreamInterruptedError, match="sent a piece that does not fit the protocol"):
        async for delta in broken.stream(ASK, scope=SCOPE):
            got.append(delta.content)
    assert got == ["Yes"]

    nothing = served_by(lambda request: httpx.Response(200, content=b"", headers=sse))
    with pytest.raises(TransientError, match="closed the stream before the answer was complete"):
        _ = [delta async for delta in nothing.stream(ASK, scope=SCOPE)]

    for answer in (httpx.Response(200, json=["ok"]), httpx.Response(200, content=b"<html>")):
        report = served_by(lambda request, answer=answer: answer)
        with pytest.raises(TransientError, match="health report"):
            await report.health()
    down = served_by(
        lambda request: httpx.Response(503, json={"error": {"type": "unavailable", "message": "starting"}})
    )
    with pytest.raises(TransientError, match="starting"):
        await down.health()


async def test_a_service_that_cannot_be_reached_is_a_transient_failure() -> None:
    def refuse(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused")

    def stall(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("no answer")

    unreachable, slow = served_by(refuse), served_by(stall)
    with pytest.raises(TransientError, match=r"could not reach the gateway at http://gateway.test"):
        await unreachable.complete(ASK, scope=SCOPE)
    with pytest.raises(TransientError, match="could not reach"):
        await unreachable.health()
    with pytest.raises(TransientError, match="could not reach"):
        _ = [delta async for delta in unreachable.stream(ASK, scope=SCOPE)]
    with pytest.raises(TimeoutError, match="did not answer in time"):
        await slow.complete(ASK, scope=SCOPE)
    with pytest.raises(TimeoutError, match="did not answer in time"):
        await slow.health()
    with pytest.raises(TimeoutError, match="did not answer in time"):
        _ = [delta async for delta in slow.stream(ASK, scope=SCOPE)]


async def test_a_connection_lost_in_the_middle_of_a_stream_is_an_interrupted_stream() -> None:
    class Dropping(httpx.AsyncByteStream):
        def __init__(self, error: Exception) -> None:
            self.error = error

        async def __aiter__(self) -> AsyncIterator[bytes]:
            yield b'data: {"content": "Yes"}\n\n'
            raise self.error

    for error, text in [
        (httpx.ReadError("reset"), "the connection to the gateway was lost"),
        (httpx.ReadTimeout("stalled"), "stopped sending in the middle of an answer"),
    ]:
        remote = served_by(
            lambda request, error=error: httpx.Response(
                200, stream=Dropping(error), headers={"content-type": "text/event-stream"}
            )
        )
        got: list[str] = []
        with pytest.raises(StreamInterruptedError, match=text):
            async for delta in remote.stream(ASK, scope=SCOPE):
                got.append(delta.content)
        assert got == ["Yes"]
