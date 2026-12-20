"""Webhooks: what is found, what is sent, signatures, retries and filters.

The receiver is an httpx mock transport, and every part of the application shares one fake
clock, so retries come due when the test moves the clock on.
"""

from __future__ import annotations

import json
import os
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any

import httpx
import pytest

from honeyguide.core import Principal, Scope
from honeyguide.core.clock import FakeClock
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
    """Records the requests it gets and answers with the statuses it is given, then 200."""

    def __init__(self, *statuses: int) -> None:
        self.statuses = list(statuses)
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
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
