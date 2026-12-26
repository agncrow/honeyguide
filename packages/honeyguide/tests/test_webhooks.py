"""Webhooks: what is found, what is sent, signatures, retries and filters.

The receiver is an httpx mock transport, and every part of the application shares one fake
clock, so retries come due when the test moves the clock on.
"""

from __future__ import annotations

import asyncio
import json
import os
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any

import httpx
import pytest

from honeyguide.core import Principal, Scope
from honeyguide.core.clock import FakeClock
from honeyguide.core.db import Database
from honeyguide.core.errors import ConfigurationError
from honeyguide.core.testing import PG_DSN_ENV, open_test_database
from honeyguide.server import (
    EVENT_TYPES,
    ApiKey,
    Webhook,
    WebhookDispatcher,
    api_app,
    sign_payload,
    verify_signature,
)
from lead_assignment.app import App, build_app
from lead_assignment.data import seed

SECRET = "webhook-secret-0123456789"
URL = "https://hooks.example.test/honeyguide"
WORKFLOW = "lead-assignment"
SCOPE = Scope.system("acme", "lead-router")
DANA = Scope(tenant_id="acme", principal=Principal(id="dana", roles=("approver",)))


class Receiver:
    """Records the requests it gets and answers with the statuses it is given, then 200.

    ``on_request`` runs while a request is being answered, with the number of requests so far.
    """

    def __init__(self, *statuses: int) -> None:
        self.statuses = list(statuses)
        self.requests: list[httpx.Request] = []
        self.on_request: Callable[[int], Awaitable[None]] | None = None

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.on_request is not None:
            await self.on_request(len(self.requests))
        return httpx.Response(self.statuses.pop(0) if self.statuses else 200)

    def bodies(self) -> list[dict[str, Any]]:
        return [json.loads(request.content) for request in self.requests]

    def types(self) -> list[str]:
        return [body["type"] for body in self.bodies()]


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

    async def make(receiver: Receiver, *hooks: Webhook, **options: Any) -> WebhookDispatcher:
        client = httpx.AsyncClient(transport=httpx.MockTransport(receiver))
        sender = WebhookDispatcher(
            app.runtime.db,
            list(hooks) or [Webhook(URL, secret=SECRET)],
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


def later(app: App, seconds: float = 1.0) -> None:
    app.runtime.clock.advance(seconds)  # type: ignore[attr-defined]


async def queue(sender: WebhookDispatcher, webhook_id: str, *event_ids: str) -> None:
    """Record deliveries that are due, oldest first, as a round of the dispatcher does."""
    now = sender.clock.now()
    for number, event_id in enumerate(event_ids):
        await sender.db.execute(
            "INSERT INTO hg_webhook_deliveries "
            "(webhook_id, event_id, tenant_id, type, payload, next_attempt_at, created_at) "
            "VALUES (:webhook_id, :event_id, 'acme', 'run.completed', :payload, :due, :now)",
            {
                "webhook_id": webhook_id,
                "event_id": event_id,
                "payload": json.dumps({"id": event_id, "type": "run.completed"}),
                "due": now - len(event_ids) + number,
                "now": now,
            },
        )


async def until(condition: Callable[[], bool]) -> None:
    async with asyncio.timeout(10):
        while not condition():  # noqa: ASYNC110 - the test watches from outside
            await asyncio.sleep(0.005)


async def test_a_run_that_ends_is_sent_once_signed(app: App, dispatcher: Make) -> None:
    receiver = Receiver()
    sender = await dispatcher(receiver)
    before = await run_lead(app, "L-1001")
    first = await sender.tick()
    assert (first.found, receiver.requests) == (0, []), "what ended before the first round is not sent"

    app.runtime.clock.advance(1)  # type: ignore[attr-defined]
    run_id = await run_lead(app, "L-1002")
    tick = await sender.tick()
    assert (tick.found, tick.queued, tick.delivered) == (1, 1, 1)
    (request,) = receiver.requests
    body = json.loads(request.content)
    assert body["type"] == "run.completed"
    assert body["tenant_id"] == "acme"
    assert body["data"]["run_id"] == run_id != before
    assert body["data"]["workflow"] == WORKFLOW
    assert body["data"]["result"]["owner_id"]
    assert "state" not in body["data"] and "input" not in body["data"]
    assert request.headers["honeyguide-event-id"] == body["id"]
    assert request.headers["honeyguide-event-type"] == "run.completed"
    assert verify_signature(
        SECRET,
        request.content,
        signature=request.headers["honeyguide-signature"],
        timestamp=request.headers["honeyguide-timestamp"],
        now=app.runtime.clock.now(),
    )

    again = await sender.tick()
    assert (again.found, again.delivered, len(receiver.requests)) == (0, 0, 1)
    # A second dispatcher, as after a restart, looks back and recognises what was sent.
    restarted = await dispatcher(receiver)
    assert (await restarted.tick()).delivered == 0
    assert len(receiver.requests) == 1


async def test_approvals_are_sent_when_asked_for_and_when_decided(app: App, dispatcher: Make) -> None:
    receiver = Receiver()
    sender = await dispatcher(receiver, Webhook(URL, secret=SECRET, events=["approval.*"]))
    await sender.tick()
    app.runtime.clock.advance(1)  # type: ignore[attr-defined]

    run_id = await run_lead(app, "L-1005")
    await sender.tick()
    (asked,) = receiver.bodies()
    assert asked["type"] == "approval.requested"
    assert asked["data"]["run_id"] == run_id
    assert asked["data"]["action"] == "lead.set_qualification"
    assert asked["data"]["status"] == "pending"
    assert "diff" not in asked["data"]

    app.runtime.clock.advance(1)  # type: ignore[attr-defined]
    await app.plane.approvals.approve(asked["data"]["approval_id"], scope=DANA, comment="fine")
    await sender.tick()
    assert receiver.types() == ["approval.requested", "approval.approved"]
    decided = receiver.bodies()[1]["data"]
    assert decided["decisions"][0]["approver"] == "dana"
    assert decided["decided_at"] is not None


async def test_a_failed_delivery_is_tried_again_later(app: App, dispatcher: Make) -> None:
    receiver = Receiver(500, 503)
    sender = await dispatcher(receiver, retry_schedule=[10, 60], max_attempts=3)
    await sender.tick()
    app.runtime.clock.advance(1)  # type: ignore[attr-defined]
    await run_lead(app, "L-1001")

    assert (await sender.tick()).retrying == 1
    assert (await sender.tick()).delivered == 0, "not due yet"
    app.runtime.clock.advance(10)  # type: ignore[attr-defined]
    assert (await sender.tick()).retrying == 1
    app.runtime.clock.advance(60)  # type: ignore[attr-defined]
    assert (await sender.tick()).delivered == 1
    assert len(receiver.requests) == 3
    assert len({request.headers["honeyguide-event-id"] for request in receiver.requests}) == 1
    (delivery,) = await sender.deliveries()
    assert (delivery["status"], delivery["attempts"], delivery["last_status"]) == ("delivered", 3, 200)


async def test_a_delivery_is_given_up_after_its_last_attempt_and_can_be_sent_again(
    app: App, dispatcher: Make
) -> None:
    stubborn = Receiver(500, 500, 500)
    quitter = await dispatcher(
        stubborn, Webhook(URL, secret=SECRET, name="flaky"), retry_schedule=[1], max_attempts=2
    )
    await quitter.tick()
    app.runtime.clock.advance(1)  # type: ignore[attr-defined]
    await run_lead(app, "L-1002")
    await quitter.tick()
    app.runtime.clock.advance(1)  # type: ignore[attr-defined]
    assert (await quitter.tick()).failed == 1
    (failed,) = await quitter.deliveries(status="failed")
    assert failed["last_error"] == "the receiver answered 500"
    assert await quitter.redeliver("flaky", failed["event_id"])
    assert (await quitter.tick()).failed == 0
    assert len(stubborn.requests) == 3


async def test_a_webhook_gets_only_the_events_and_tenants_it_asked_for(app: App, dispatcher: Make) -> None:
    receiver = Receiver()
    sender = await dispatcher(
        receiver,
        Webhook(URL, secret=SECRET, name="failures", events=["run.failed"]),
        Webhook(URL, secret=SECRET, name="globex", tenants=["globex"]),
        Webhook(URL, secret=SECRET, name="acme-runs", events=["run.*"], tenants=["acme"]),
    )
    await sender.tick()
    app.runtime.clock.advance(1)  # type: ignore[attr-defined]
    await run_lead(app, "L-1001")
    await sender.tick()
    assert receiver.types() == ["run.completed"]
    (delivery,) = await sender.deliveries()
    assert delivery["webhook_id"] == "acme-runs"


async def test_old_delivery_records_go_and_those_still_needed_stay(app: App, dispatcher: Make) -> None:
    clock: FakeClock = app.runtime.clock  # type: ignore[assignment]
    sender = await dispatcher(Receiver(200, 500))
    await sender.tick()
    clock.advance(1)
    await run_lead(app, "L-1001")
    assert (await sender.tick()).delivered == 1
    clock.advance(1)
    await run_lead(app, "L-1002")
    assert (await sender.tick()).retrying == 1
    asking = await app.runtime.run(WORKFLOW, {"lead_id": "L-1005"}, scope=SCOPE)
    (pending,) = await app.plane.approvals.list_requests(tenant_id="acme")
    for approval_id in (pending.approval_id, "apr_decided_long_ago"):
        await app.runtime.db.execute(
            "INSERT INTO hg_slack_messages (approval_id, channel, ts, posted_at) VALUES (:id, 'C1', '1.1', :at)",
            {"id": approval_id, "at": clock.now()},
        )
    clock.advance(10 * 86_400)

    preview = await sender.prune(7 * 86_400, dry_run=True)
    assert (preview.deliveries, preview.slack_messages, preview.dry_run) == (1, 1, True)
    assert len(await sender.deliveries()) == 2
    report = await sender.prune(7 * 86_400)
    assert (report.deliveries, report.slack_messages, report.dry_run) == (1, 1, False)
    (waiting,) = await sender.deliveries()
    assert waiting["status"] == "pending", "a delivery still being tried stays"
    kept = await app.runtime.db.fetch_all("SELECT approval_id FROM hg_slack_messages")
    assert [row["approval_id"] for row in kept] == [pending.approval_id], "its request still waits"
    assert asking.status.value == "waiting"


async def test_approvals_are_found_when_their_table_comes_after_the_dispatcher(db: Database) -> None:
    receiver = Receiver()
    clock = FakeClock()
    async with httpx.AsyncClient(transport=httpx.MockTransport(receiver)) as client:
        sender = WebhookDispatcher(db, [Webhook(URL, secret=SECRET)], clock=clock, client=client)
        await sender.migrate()  # as a service does that starts before the application
        await sender.tick()
        app = await build_app(db, clock=clock)
        await seed(app.crm, app.memory, "acme")
        await sender.tick()
        later(app)
        await run_lead(app, "L-1005")
        await sender.tick()
    assert receiver.types() == ["approval.requested"]


async def test_a_round_that_fails_halfway_is_done_again(
    app: App, dispatcher: Make, monkeypatch: pytest.MonkeyPatch
) -> None:
    receiver = Receiver()
    sender = await dispatcher(receiver)
    await sender.tick()
    later(app)
    await run_lead(app, "L-1001")
    db = sender.db

    def lost(name: str) -> Callable[..., Awaitable[Any]]:
        async def fail(sql: str, params: Any = None) -> Any:
            if "INSERT INTO hg_webhook_deliveries" in sql:
                raise ConnectionResetError("the database went away")
            return await getattr(type(db), name)(db, sql, params)

        return fail

    with monkeypatch.context() as patch:
        for name in ("execute", "fetch_many"):
            patch.setattr(db, name, lost(name))
        with pytest.raises(ConnectionResetError):
            await sender.tick()
    assert receiver.requests == []
    await sender.tick()
    assert receiver.types() == ["run.completed"]


async def test_an_event_that_cannot_be_put_together_does_not_take_others_with_it(
    app: App, dispatcher: Make, caplog: pytest.LogCaptureFixture
) -> None:
    receiver = Receiver()
    sender = await dispatcher(receiver)
    await sender.tick()
    later(app)
    first = await run_lead(app, "L-1001")
    later(app)
    broken = await run_lead(app, "L-1002")
    await sender.db.execute(
        "UPDATE hg_runs SET usage = :usage WHERE run_id = :run_id", {"usage": '"lost"', "run_id": broken}
    )
    later(app)
    last = await run_lead(app, "L-1002")

    await sender.tick()
    assert [body["data"]["run_id"] for body in receiver.bodies()] == [first, last]
    assert "cannot be put together" in caplog.text
    await sender.tick()
    assert len(receiver.requests) == 2


async def test_a_database_that_is_down_while_an_event_is_read_loses_nothing(
    app: App, dispatcher: Make, monkeypatch: pytest.MonkeyPatch
) -> None:
    receiver = Receiver()
    sender = await dispatcher(receiver)
    await sender.tick()
    later(app)
    await run_lead(app, "L-1001")

    async def unreachable(run_id: str) -> Any:
        raise ConnectionRefusedError("the database went away")

    with monkeypatch.context() as patch:
        patch.setattr(sender._runs, "get_run", unreachable)
        with pytest.raises(ConnectionRefusedError):
            await sender.tick()
    await sender.tick()
    assert receiver.types() == ["run.completed"]


async def test_events_go_out_in_the_order_things_happened(app: App, dispatcher: Make) -> None:
    receiver = Receiver()
    sender = await dispatcher(receiver)
    await sender.tick()
    later(app)
    await run_lead(app, "L-1005")
    later(app)
    (request,) = await app.plane.approvals.list_requests(tenant_id="acme")
    await app.plane.approvals.reject(request.approval_id, scope=DANA)
    later(app)
    await run_lead(app, "L-1001")
    await sender.tick()
    assert receiver.types()[:3] == ["approval.requested", "approval.rejected", "run.completed"]


async def test_a_backlog_is_sent_in_one_round_whatever_the_batch_size(app: App, dispatcher: Make) -> None:
    receiver = Receiver()
    sender = await dispatcher(receiver, batch_size=2)
    await sender.tick()
    runs = []
    for _ in range(3):
        later(app, 60)  # longer than the look back
        runs += [await run_lead(app, "L-1001") for _ in range(3)]  # all at the same moment
    tick = await sender.tick()
    assert (tick.found, tick.queued, tick.delivered) == (9, 9, 9)
    assert sorted(body["data"]["run_id"] for body in receiver.bodies()) == sorted(runs)


async def test_deliveries_for_a_webhook_that_is_gone_do_not_crowd_out_the_others(
    app: App, dispatcher: Make
) -> None:
    receiver = Receiver()
    sender = await dispatcher(receiver, batch_size=2)
    await sender.tick()
    await queue(sender, "removed-last-month", "evt_1", "evt_2", "evt_3")
    later(app)
    await run_lead(app, "L-1001")
    assert (await sender.tick()).delivered == 1
    assert receiver.types() == ["run.completed"]


async def test_a_delivery_is_not_sent_twice_when_a_round_takes_long(app: App, dispatcher: Make) -> None:
    hook = Webhook(URL, secret=SECRET, name="slow")
    slow, other = Receiver(), Receiver()
    first, second = await dispatcher(slow, hook), await dispatcher(other, hook)
    await queue(first, "slow", "evt_1", "evt_2")

    async def answer(count: int) -> None:
        if count == 1:
            later(app, 60)  # longer than a claim lasts
        else:
            await second.deliver()  # the other dispatcher's round, while this one still waits

    slow.on_request = answer
    assert await first.deliver() == (2, 0, 0)
    assert (len(slow.requests), len(other.requests)) == (2, 0)


async def test_a_delivery_another_dispatcher_put_off_is_not_sent_early(app: App, dispatcher: Make) -> None:
    hook = Webhook(URL, secret=SECRET, name="busy")
    receiver, failing = Receiver(), Receiver(503)
    first, second = await dispatcher(receiver, hook), await dispatcher(failing, hook)
    await queue(first, "busy", "evt_1", "evt_2")

    async def answer(count: int) -> None:
        assert await second.deliver() == (0, 1, 0)  # the second event fails there, and has to wait

    receiver.on_request = answer
    assert await first.deliver() == (1, 0, 0)
    (waiting,) = await first.deliveries(status="pending")
    assert (waiting["event_id"], waiting["attempts"]) == ("evt_2", 1)
    assert len(receiver.requests) == 1


async def test_a_delivery_asked_for_again_while_it_is_sent_is_sent_again(app: App, dispatcher: Make) -> None:
    receiver = Receiver()
    sender = await dispatcher(receiver, Webhook(URL, secret=SECRET, name="ops"))
    await queue(sender, "ops", "evt_1")

    async def answer(count: int) -> None:
        if count == 1:
            assert await sender.redeliver("ops", "evt_1")

    receiver.on_request = answer
    await sender.tick()
    await sender.tick()
    assert len(receiver.requests) == 2
    (delivery,) = await sender.deliveries()
    assert (delivery["status"], delivery["attempts"]) == ("delivered", 1)


async def test_a_receiver_that_does_not_answer_is_asked_once_a_round(app: App, dispatcher: Make) -> None:
    asked: list[str] = []

    def answer(request: httpx.Request) -> httpx.Response:
        asked.append(request.url.host)
        if request.url.host == "dead.example.test":
            raise httpx.ConnectTimeout("no answer", request=request)
        return httpx.Response(200)

    async with httpx.AsyncClient(transport=httpx.MockTransport(answer)) as client:
        sender = WebhookDispatcher(
            app.runtime.db,
            [
                Webhook("https://dead.example.test/in", secret=SECRET, name="dead"),
                Webhook("https://ops.example.test/in", secret=SECRET, name="ops"),
            ],
            clock=app.runtime.clock,
            client=client,
        )
        await sender.migrate()
        await queue(sender, "dead", "evt_1", "evt_2", "evt_3")
        await queue(sender, "ops", "evt_1", "evt_2", "evt_3")
        assert await sender.deliver() == (3, 1, 0)
        assert (asked.count("dead.example.test"), asked.count("ops.example.test")) == (1, 3)
        # The others keep their place, and only the one that was tried has to wait.
        assert await sender.deliver() == (0, 1, 0)
        waiting = {row["event_id"]: row["attempts"] for row in await sender.deliveries(status="pending")}
        assert waiting == {"evt_1": 1, "evt_2": 1, "evt_3": 0}


async def test_a_slow_receiver_does_not_hold_up_the_others(app: App) -> None:
    release = asyncio.Event()
    asked: list[str] = []

    async def answer(request: httpx.Request) -> httpx.Response:
        asked.append(request.url.host)
        if request.url.host == "slow.example.test":
            await release.wait()
        return httpx.Response(200)

    async with httpx.AsyncClient(transport=httpx.MockTransport(answer)) as client:
        sender = WebhookDispatcher(
            app.runtime.db,
            [
                Webhook("https://slow.example.test/in", secret=SECRET, name="slow"),
                Webhook("https://ops.example.test/in", secret=SECRET, name="ops"),
            ],
            clock=app.runtime.clock,
            client=client,
            poll_interval=0.01,
        )
        await sender.migrate()
        await sender.collect()
        stop = asyncio.Event()
        running = asyncio.create_task(sender.run(stop=stop))
        try:
            for expected in (1, 2, 3):
                later(app)
                await run_lead(app, "L-1001")
                await until(lambda expected=expected: asked.count("ops.example.test") == expected)  # type: ignore[misc]
            assert asked.count("slow.example.test") == 1, "it still has the first request"
            release.set()
            await until(lambda: asked.count("slow.example.test") == 3)
        finally:
            release.set()
            stop.set()
            await running


async def test_a_dispatcher_that_is_stopped_starts_no_other_attempt(app: App, dispatcher: Make) -> None:
    receiver = Receiver()
    sender = await dispatcher(receiver, Webhook(URL, secret=SECRET, name="ops"), poll_interval=0.01)
    await queue(sender, "ops", "evt_1", "evt_2", "evt_3")
    stop = asyncio.Event()

    async def answer(count: int) -> None:
        stop.set()

    receiver.on_request = answer
    async with asyncio.timeout(10):
        await sender.run(stop=stop)
    assert len(receiver.requests) == 1
    counted = [row["status"] for row in await sender.deliveries()]
    assert sorted(counted) == ["delivered", "pending", "pending"], "the attempt under way was finished"


async def test_a_cancelled_dispatcher_leaves_nothing_running(app: App, dispatcher: Make) -> None:
    receiver = Receiver()
    sender = await dispatcher(receiver, Webhook(URL, secret=SECRET, name="ops"), poll_interval=0.01)
    await queue(sender, "ops", "evt_1")

    async def answer(count: int) -> None:
        await asyncio.sleep(3600)

    receiver.on_request = answer
    before = asyncio.all_tasks()
    running = asyncio.create_task(sender.run())
    await until(lambda: len(receiver.requests) == 1)
    running.cancel()
    with pytest.raises(asyncio.CancelledError):
        await running
    assert asyncio.all_tasks() == before


async def test_an_attempt_ends_when_its_claim_does(
    app: App, dispatcher: Make, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A receiver that sends its answer a little at a time stays within every time limit of
    # the HTTP client, so the dispatcher has a limit of its own.
    monkeypatch.setattr("honeyguide.server.webhooks._CLAIM_SLACK", 0.0)
    receiver = Receiver()
    sender = await dispatcher(receiver, Webhook(URL, secret=SECRET, name="drip", timeout=0.05))
    await queue(sender, "drip", "evt_1")

    async def answer(count: int) -> None:
        await asyncio.sleep(3600)

    receiver.on_request = answer
    async with asyncio.timeout(10):
        assert await sender.deliver() == (0, 1, 0)
    (delivery,) = await sender.deliveries()
    assert delivery["last_error"] == "no answer within 0.05 seconds"


async def test_the_api_service_sends_webhooks_while_it_runs(app: App) -> None:
    receiver = Receiver()
    service = api_app(app.runtime, api_keys=[ApiKey("key-0123456789abcdef", tenant="acme")])
    assert service.dispatcher is None
    service = api_app(
        app.runtime,
        api_keys=[ApiKey("key-0123456789abcdef", tenant="acme")],
        webhooks=[Webhook(URL, secret=SECRET)],
    )
    assert service.dispatcher is not None
    service.dispatcher._client = httpx.AsyncClient(transport=httpx.MockTransport(receiver))
    service.dispatcher.poll_interval = 0.01
    await service.startup()
    try:
        assert service._dispatching is not None and not service._dispatching.done()
    finally:
        await service.shutdown()
    assert service._dispatching is None


def test_webhooks_are_checked_when_they_are_made() -> None:
    with pytest.raises(ConfigurationError, match="http or https"):
        Webhook("ftp://example.test", secret=SECRET)
    with pytest.raises(ConfigurationError, match="16 characters"):
        Webhook(URL, secret="short")
    with pytest.raises(ConfigurationError, match=r"unknown webhook event 'run\.finished'"):
        Webhook(URL, secret=SECRET, events=["run.finished"])
    with pytest.raises(ConfigurationError, match="same name"):
        WebhookDispatcher(None, [Webhook(URL, secret=SECRET), Webhook(URL, secret=SECRET)])  # type: ignore[arg-type]
    hook = Webhook(URL, secret=SECRET, events=["approval.*"])
    assert hook.wants("approval.expired", "acme") and not hook.wants("run.failed", "acme")
    assert SECRET not in repr(hook)
    assert "run.completed" in EVENT_TYPES


def test_a_signature_fails_for_another_body_secret_or_an_old_request() -> None:
    body = b'{"id":"evt_1"}'
    signature = sign_payload(SECRET, 1_700_000_000, body)
    assert verify_signature(SECRET, body, signature=signature, timestamp="1700000000", now=1_700_000_100)
    assert not verify_signature(
        SECRET, body + b" ", signature=signature, timestamp=1_700_000_000, now=1_700_000_000
    )
    assert not verify_signature(
        "another-secret-123456", body, signature=signature, timestamp=1_700_000_000, now=1_700_000_000
    )
    assert not verify_signature(SECRET, body, signature=signature, timestamp=1_700_000_000, now=1_700_001_000)
    assert not verify_signature(SECRET, body, signature=signature, timestamp="soon", now=1_700_000_000)
    assert not verify_signature(SECRET, body, signature=signature, timestamp="9" * 400, now=1_700_000_000)
    for strange in ("v1=é", "v1=\udc80", ""):
        assert not verify_signature(
            SECRET, body, signature=strange, timestamp=1_700_000_000, now=1_700_000_000
        )
