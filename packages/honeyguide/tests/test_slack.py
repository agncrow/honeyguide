"""Approvals in Slack: the message, the buttons, and the message kept up to date.

Slack is a mock transport that records every call. Presses of the buttons are sent to the
service the way Slack sends them: a signed form with a JSON payload.
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from dataclasses import dataclass, replace
from typing import Any
from urllib.parse import urlencode

import httpx
import pytest

from honeyguide.actions import ApprovalRequest, ApprovalStatus, ApprovalVote
from honeyguide.core import Principal, Scope
from honeyguide.core.actions import ActionDiff, FieldChange
from honeyguide.core.clock import FakeClock
from honeyguide.core.db import Database
from honeyguide.core.errors import ConfigurationError
from honeyguide.server import ApiApp, ApiKey, SlackApprovals, api_app, slack_signature
from lead_assignment.app import App, build_app
from lead_assignment.data import seed

SECRET = "slack-signing-secret"
KEY = "key-for-acme-0123456789"
RESPONSE_URL = "https://hooks.slack.test/actions/T1/1/abc"
SCOPE = Scope.system("acme", "lead-router")
DANA = Scope(tenant_id="acme", principal=Principal(id="dana", roles=("approver",)))


class FakeSlack:
    """Answers Slack's Web API and response URLs, and remembers what it was sent."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.errors: dict[str, str] = {}
        self.posted = 0
        self.down = False

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if self.down:
            raise httpx.ConnectError("Slack is down", request=request)
        body = json.loads(request.content) if request.content else {}
        url = str(request.url)
        if url.startswith(RESPONSE_URL):
            self.calls.append(("response_url", body))
            return httpx.Response(200, text="ok")
        method = request.url.path.rsplit("/", 1)[-1]
        assert request.headers["authorization"] == "Bearer xoxb-test"
        self.calls.append((method, body))
        if method in self.errors:
            return httpx.Response(200, json={"ok": False, "error": self.errors[method]})
        if method == "chat.postMessage":
            self.posted += 1
            return httpx.Response(
                200, json={"ok": True, "channel": body["channel"], "ts": f"1700000000.00{self.posted}"}
            )
        return httpx.Response(200, json={"ok": True, "channel": body.get("channel"), "ts": body.get("ts")})

    def of(self, method: str) -> list[dict[str, Any]]:
        return [body for name, body in self.calls if name == method]


@dataclass
class Setup:
    app: App
    service: ApiApp
    slack: FakeSlack
    http: httpx.AsyncClient

    async def tick(self) -> None:
        assert self.service.dispatcher is not None
        await self.service.dispatcher.tick()

    def advance(self, seconds: float = 1.0) -> None:
        self.app.runtime.clock.advance(seconds)  # type: ignore[attr-defined]

    async def press(
        self, button: str, value: str, user: str = "U_DANA", *, ts: str = "1700000000.001"
    ) -> httpx.Response:
        payload = {
            "type": "block_actions",
            "user": {"id": user, "username": user.lower()},
            "container": {"type": "message", "message_ts": ts, "channel_id": "C1"},
            "channel": {"id": "C1"},
            "response_url": RESPONSE_URL,
            "actions": [
                {"action_id": button, "block_id": "honeyguide_decision", "value": value, "type": "button"}
            ],
        }
        body = urlencode({"payload": json.dumps(payload)}).encode()
        timestamp = str(int(self.app.runtime.clock.now()))
        return await self.http.post(
            "/v1/slack/interactions",
            content=body,
            headers={
                "content-type": "application/x-www-form-urlencoded",
                "x-slack-request-timestamp": timestamp,
                "x-slack-signature": slack_signature(SECRET, timestamp, body),
            },
        )


@pytest.fixture
async def setup(db: Database) -> AsyncIterator[Setup]:
    app = await build_app(db, clock=FakeClock())
    await seed(app.crm, app.memory, "acme")
    fake = FakeSlack()
    client = httpx.AsyncClient(transport=httpx.MockTransport(fake))
    slack = SlackApprovals(
        token="xoxb-test",
        signing_secret=SECRET,
        channel="C1",
        tenant="acme",
        people={"U_DANA": Principal(id="dana", roles=("approver",)), "U_LEO": Principal(id="leo")},
        client=client,
    )
    service = api_app(app.runtime, plane=app.plane, api_keys=[ApiKey(KEY, tenant="acme")], slack=slack)
    assert service.dispatcher is not None
    await service.dispatcher.migrate()
    await service.dispatcher.tick()  # the first round only marks where the scans start
    app.runtime.clock.advance(1)  # type: ignore[attr-defined]
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=service),
        base_url="http://honeyguide.test",
        headers={"authorization": f"Bearer {KEY}"},
    ) as http:
        try:
            yield Setup(app, service, fake, http)
        finally:
            await client.aclose()
            assert app.router is not None
            await app.router.aclose()


async def waiting_run(setup: Setup) -> str:
    record = await setup.app.runtime.run("lead-assignment", {"lead_id": "L-1005"}, scope=SCOPE)
    assert record.status.value == "waiting"
    return record.run_id


def button_value(message: dict[str, Any]) -> str:
    (actions,) = [block for block in message["blocks"] if block["type"] == "actions"]
    values = {element["action_id"]: element["value"] for element in actions["elements"]}
    assert values["honeyguide_approve"] == values["honeyguide_reject"]
    return str(values["honeyguide_approve"])


def has_buttons(message: dict[str, Any]) -> bool:
    return any(block["type"] == "actions" for block in message["blocks"])


def text_of(message: dict[str, Any]) -> str:
    parts: list[str] = []
    for block in message["blocks"]:
        if "text" in block:
            parts.append(block["text"]["text"])
        parts.extend(field["text"] for field in block.get("fields", []))
        parts.extend(
            element.get("text", "") for element in block.get("elements", []) if block["type"] == "context"
        )
    return "\n".join(parts)


async def test_a_request_is_posted_with_the_change_and_buttons_once(setup: Setup) -> None:
    run_id = await waiting_run(setup)
    await setup.tick()
    await setup.tick()

    (message,) = setup.slack.of("chat.postMessage")
    assert message["channel"] == "C1"
    assert message["text"].startswith("Approval needed: ")
    shown = text_of(message)
    assert "*Action*\nlead.set_qualification" in shown
    assert f"*Run*\n{run_id}" in shown
    assert "*Approvals*\n0 of 1" in shown
    assert (
        "*Why a person decides*\n• the data behind this proposal was flagged as a suspected prompt injection"
        in shown
    )
    assert "*The change*\nupdate Lead L-1005 in crm" in shown
    (request,) = await setup.app.plane.approvals.list_requests(tenant_id="acme")
    assert json.loads(button_value(message)) == {
        "approval_id": request.approval_id,
        "diff_hash": request.diff_hash,
    }
    row = await setup.app.runtime.db.fetch_one("SELECT channel, ts FROM hg_slack_messages")
    assert row is not None and (row["channel"], row["ts"]) == ("C1", "1700000000.001")


async def test_a_press_of_approve_decides_as_the_person_and_updates_the_message(setup: Setup) -> None:
    run_id = await waiting_run(setup)
    await setup.tick()
    (message,) = setup.slack.of("chat.postMessage")

    answer = await setup.press("honeyguide_approve", button_value(message))
    assert (answer.status_code, answer.content) == (200, b"")

    (request,) = await setup.app.plane.approvals.list_requests(tenant_id="acme", status=None)
    assert request.status is ApprovalStatus.APPROVED
    assert [(vote.approver, vote.comment) for vote in request.decisions] == [("dana", "in Slack")]
    (update,) = setup.slack.of("chat.update")
    assert (update["channel"], update["ts"]) == ("C1", "1700000000.001")
    assert update["text"].startswith("Approved: ")
    assert not has_buttons(update)
    assert "Approved by <@U_DANA>: in Slack" in text_of(update)

    # The run goes on to the next request, which gets a message of its own.
    await setup.app.runtime.drain()
    setup.advance()
    await setup.tick()
    posted = setup.slack.of("chat.postMessage")
    assert len(posted) == 2
    assert "*Action*\nlead.assign_owner" in text_of(posted[1])
    assert (await setup.app.runtime.get(run_id)).status.value == "waiting"


async def test_someone_who_may_not_decide_is_told_privately(setup: Setup) -> None:
    await waiting_run(setup)
    await setup.tick()
    value = button_value(setup.slack.of("chat.postMessage")[0])

    await setup.press("honeyguide_approve", value, user="U_STRANGER")
    await setup.press("honeyguide_reject", value, user="U_LEO")

    replies = setup.slack.of("response_url")
    assert [reply["response_type"] for reply in replies] == ["ephemeral", "ephemeral"]
    assert replies[0]["text"].startswith("Honeyguide does not know you yet")
    assert replies[1]["text"].startswith("Nothing was decided: ")
    assert setup.slack.of("chat.update") == []
    (request,) = await setup.app.plane.approvals.list_requests(tenant_id="acme")
    assert request.status is ApprovalStatus.PENDING


async def test_a_decision_made_elsewhere_updates_the_message_and_a_late_press_is_told(setup: Setup) -> None:
    await waiting_run(setup)
    await setup.tick()
    value = button_value(setup.slack.of("chat.postMessage")[0])
    (request,) = await setup.app.plane.approvals.list_requests(tenant_id="acme")

    setup.advance()
    await setup.app.plane.approvals.reject(request.approval_id, scope=DANA, comment="wrong owner")
    await setup.tick()
    (update,) = setup.slack.of("chat.update")
    assert update["text"].startswith("Rejected: ")
    assert not has_buttons(update)
    assert "Rejected by <@U_DANA>: wrong owner" in text_of(update)

    await setup.press("honeyguide_approve", value)
    assert setup.slack.of("response_url")[-1]["text"] == "This request is already rejected."


async def test_presses_that_slack_did_not_sign_are_refused(setup: Setup) -> None:
    body = urlencode({"payload": json.dumps({"type": "block_actions"})}).encode()
    now = str(int(setup.app.runtime.clock.now()))
    unsigned = await setup.http.post(
        "/v1/slack/interactions", content=body, headers={"x-slack-request-timestamp": now}
    )
    assert unsigned.status_code == 401
    old = str(int(setup.app.runtime.clock.now()) - 600)
    stale = await setup.http.post(
        "/v1/slack/interactions",
        content=body,
        headers={"x-slack-request-timestamp": old, "x-slack-signature": slack_signature(SECRET, old, body)},
    )
    assert stale.status_code == 401
    wrong = await setup.http.post(
        "/v1/slack/interactions",
        content=body,
        headers={"x-slack-request-timestamp": now, "x-slack-signature": slack_signature("other", now, body)},
    )
    assert wrong.status_code == 401
    for signature, sent in ((b"v0=\xe9", now), (slack_signature(SECRET, now, body).encode(), "9" * 400)):
        strange = await setup.http.post(
            "/v1/slack/interactions",
            content=body,
            headers=[(b"x-slack-request-timestamp", sent.encode()), (b"x-slack-signature", signature)],
        )
        assert strange.status_code == 401
    no_payload = b"token=x"
    missing = await setup.http.post(
        "/v1/slack/interactions",
        content=no_payload,
        headers={
            "x-slack-request-timestamp": now,
            "x-slack-signature": slack_signature(SECRET, now, no_payload),
        },
    )
    assert missing.status_code == 400


async def test_a_slack_error_is_tried_again_and_a_lost_message_is_left_alone(setup: Setup) -> None:
    await waiting_run(setup)
    setup.slack.errors["chat.postMessage"] = "not_in_channel"
    await setup.tick()
    assert setup.service.dispatcher is not None
    (delivery,) = await setup.service.dispatcher.deliveries()
    assert (delivery["status"], delivery["last_error"]) == ("pending", "Slack answered not_in_channel")

    del setup.slack.errors["chat.postMessage"]
    setup.advance(10)
    await setup.tick()
    assert len(setup.slack.of("chat.postMessage")) == 2

    setup.slack.errors["chat.update"] = "message_not_found"
    (request,) = await setup.app.plane.approvals.list_requests(tenant_id="acme")
    await setup.app.plane.approvals.approve(request.approval_id, scope=DANA)
    setup.advance()
    await setup.tick()
    statuses = {row["type"]: row["status"] for row in await setup.service.dispatcher.deliveries()}
    assert statuses == {"approval.requested": "delivered", "approval.approved": "delivered"}


async def test_a_decision_stands_and_the_write_goes_on_while_slack_is_down(
    setup: Setup, monkeypatch: pytest.MonkeyPatch
) -> None:
    await waiting_run(setup)
    await setup.tick()
    rounds: list[dict[str, int]] = []
    next_round = setup.app.plane.tick

    async def tick() -> dict[str, int]:
        rounds.append(await next_round())
        return rounds[-1]

    monkeypatch.setattr(setup.app.plane, "tick", tick)
    value = button_value(setup.slack.of("chat.postMessage")[0])

    setup.slack.down = True
    assert (await setup.press("honeyguide_approve", value)).status_code == 200
    (request,) = await setup.app.plane.approvals.list_requests(tenant_id="acme", status=None)
    assert request.status is ApprovalStatus.APPROVED
    assert len(rounds) == 1, "the plane goes on at once, not at the next round of a worker"

    setup.slack.down = False
    setup.advance(10)
    await setup.tick()
    assert setup.slack.of("chat.update")[-1]["text"].startswith("Approved: ")


async def test_a_press_that_fails_on_our_side_is_answered(
    setup: Setup, monkeypatch: pytest.MonkeyPatch
) -> None:
    await waiting_run(setup)
    await setup.tick()
    value = button_value(setup.slack.of("chat.postMessage")[0])

    async def unreachable(user_id: str) -> Principal | None:
        raise ConnectionError("the directory is down")

    assert setup.service.slack is not None
    with monkeypatch.context() as patch:
        patch.setattr(setup.service, "slack", replace(setup.service.slack, resolve=unreachable))
        await setup.press("honeyguide_approve", value, user="U_NEW")
    assert setup.slack.of("response_url")[-1]["text"].startswith("Something went wrong")
    (request,) = await setup.app.plane.approvals.list_requests(tenant_id="acme")
    assert request.status is ApprovalStatus.PENDING


def _request(changes: list[FieldChange], **fields: Any) -> ApprovalRequest:
    diff = ActionDiff(connector="crm", object_type="Lead", record_id="L-1", changes=tuple(changes))
    return ApprovalRequest(
        **{
            "approval_id": "appr_1",
            "action_id": "act_1",
            "tenant_id": "default",
            "status": ApprovalStatus.PENDING,
            "action": "lead.set_notes",
            "summary": diff.describe(),
            "diff": diff,
            "diff_hash": diff.hash,
            **fields,
        }
    )


@pytest.mark.parametrize("fill", ["x", "&", "\n", "é"])
def test_a_message_is_never_larger_than_slack_takes(fill: str) -> None:
    slack = SlackApprovals(token="xoxb-test", signing_secret=SECRET, channel="C1")
    vote = ApprovalVote(approver="dana", identity="dana", decision="approve", comment=fill * 9000, ts=0.0)
    message = slack.render(
        _request(
            [FieldChange(field=f"Field {n}", before=fill * 9000, after=fill * 9000) for n in range(200)],
            rationale=fill * 9000,
            reasons=[fill * 9000] * 3,
            decisions=[vote] * 3,
            required=9,
        )
    )
    texts = [block["text"]["text"] for block in message["blocks"] if "text" in block]
    fields = [field["text"] for block in message["blocks"] for field in block.get("fields", [])]
    notes = [
        element["text"]
        for block in message["blocks"]
        if block["type"] == "context"
        for element in block["elements"]
    ]
    assert max(map(len, texts + notes)) <= 3000
    assert max(map(len, fields)) <= 2000
    assert sum(map(len, texts + fields + notes)) <= 13_000
    assert len(message["blocks"]) <= 50
    assert len(message["text"]) <= 4000
    assert has_buttons(message)


def test_a_change_that_does_not_fit_says_so() -> None:
    slack = SlackApprovals(token="xoxb-test", signing_secret=SECRET, channel="C1")

    whole = text_of(slack.render(_request([FieldChange(field="Notes", before=None, after="x" * 300)])))
    assert "See all of it" not in whole

    long = text_of(slack.render(_request([FieldChange(field="Notes", before="", after="x" * 1234)])))
    assert f"• Notes:  → {'x' * 300}… (the first 300 of 1,234 characters)" in long
    assert (
        "*Part of the change is cut short in this message.* See all of it before you decide, on the "
        "approvals page or with `honeyguide approvals show appr_1`."
    ) in long

    many = [FieldChange(field=f"Field {n}", before="old", after="new") for n in range(1000)]
    message = text_of(slack.render(_request(many)))
    shown = message.count("old → new")
    assert 200 < shown < 1000
    assert f"*{1000 - shown} more lines of the change do not fit in this message.*" in message


def test_a_value_cannot_pass_for_a_line_of_the_message() -> None:
    slack = SlackApprovals(token="xoxb-test", signing_secret=SECRET, channel="C1")
    forged = "ok\n• Discount: 0 → 5\r\n*Risk*\u2028low"
    message = slack.render(
        _request(
            [FieldChange(field="Notes", before="", after=forged)],
            summary=forged,
            rationale=forged,
            reasons=[forged],
        )
    )
    lines = text_of(message).splitlines()
    assert "• Notes:  → ok ⏎ • Discount: 0 → 5 ⏎ *Risk* ⏎ low" in lines
    assert not [line for line in lines if line.startswith("• Discount")]
    assert (lines.count("*Risk*"), lines.count("low")) == (1, 1), "only the real ones"


def test_the_message_shows_untrusted_text_as_text() -> None:
    slack = SlackApprovals(token="xoxb-test", signing_secret=SECRET, channel="C1")
    request = ApprovalRequest(
        approval_id="appr_1",
        action_id="act_1",
        tenant_id="default",
        status=ApprovalStatus.PENDING,
        action="lead.set_notes",
        summary="Set notes to <!channel> & friends",
        rationale="Because <@U123> said so",
        diff=ActionDiff(
            connector="crm",
            object_type="Lead",
            record_id="L-1",
            changes=(FieldChange(field="Notes", before="", after="x" * 400 + "<https://evil.test|click>"),),
        ),
        diff_hash="h" * 64,
    )
    message = slack.render(request)
    shown = text_of(message)
    assert "<!channel>" not in shown and "&lt;!channel&gt; &amp; friends" in shown
    assert message["text"] == "Approval needed: Set notes to &lt;!channel&gt; &amp; friends"
    assert (
        "<@U123>" not in shown and "The agent's reason, not checked: Because &lt;@U123&gt; said so" in shown
    )
    assert "evil.test" not in shown, "a long value is cut before the link"
    with pytest.raises(ConfigurationError, match="bot token"):
        SlackApprovals(token="", signing_secret=SECRET, channel="C1")
    assert "xoxb-test" not in repr(slack) and SECRET not in repr(slack)


def test_the_message_shows_a_delete_and_several_writes() -> None:
    slack = SlackApprovals(token="xoxb-test", signing_secret=SECRET, channel="C1")
    update = ActionDiff(
        connector="crm",
        object_type="Lead",
        record_id="L-1",
        record_version="3",
        changes=(FieldChange(field="Rating", before="cold", after="hot"),),
    )
    delete = ActionDiff(
        connector="crm",
        object_type="Lead",
        record_id="L-2",
        operation="delete",
        record_version="7",
        changes=(FieldChange(field="Company", before="Globex", after=None),),
    )
    gone = ActionDiff(connector="crm", object_type="Lead", record_id="L-3", operation="delete")
    several = ActionDiff(
        connector="crm", object_type="Lead", record_id=None, operation="several", parts=(update, delete, gone)
    )

    def shown(diff: ActionDiff) -> str:
        request = ApprovalRequest(
            approval_id="appr_1",
            action_id="act_1",
            tenant_id="default",
            status=ApprovalStatus.PENDING,
            action="lead.merge",
            summary=diff.describe(),
            diff=diff,
            diff_hash=diff.hash,
        )
        return text_of(slack.render(request))

    assert "*The change*\ndelete Lead L-2 in crm\n• Company: Globex (deleted)" in shown(delete)
    assert (
        "*The change*\n3 writes in crm, made in this order:\n"
        "1. update Lead L-1\n• Rating: cold → hot\n"
        "2. delete Lead L-2\n• Company: Globex (deleted)\n"
        "3. delete Lead L-3 (already gone)"
    ) in shown(several)
