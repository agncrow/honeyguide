"""Approvals in Slack: a message with the exact change, and buttons to approve or reject.

::

    slack = SlackApprovals(
        token=os.environ["SLACK_BOT_TOKEN"],
        signing_secret=os.environ["SLACK_SIGNING_SECRET"],
        channel="C0123456789",
        tenant="acme",
        people={"U024BE7LH": Principal(id="dana", roles=("approver",))},
    )
    app = api_app(runtime, api_keys=[...], slack=slack)

To set it up in Slack, create an app with the bot scope ``chat:write``, install it in the
workspace and invite it to the channel. Turn on Interactivity and set its Request URL to
``https://<your service>/v1/slack/interactions``. The bot token (``xoxb-...``) and the
app's signing secret go to :class:`SlackApprovals`.

What happens then:

* When a request for approval is made in the tenant, a message is posted to the channel:
  what the agent wants to do, the risk, why a person must decide, the exact change field
  by field, and the agent's own reason, marked as not checked. A value of more than 300
  characters, or a change that does not fit in a message, is shown in part: the message
  then says so and where to see the rest.
* When someone presses Approve or Reject, Slack calls the service, which checks the call
  with the signing secret. The Slack user is looked up in ``people`` (or with
  ``resolve``) and the decision is recorded as that person, under the same rules as
  anywhere else: they must be among the approvers, may not approve their own request,
  and decide on the change the message shows. Anyone who may not decide is told so in a
  message only they see.
* When a request is decided anywhere (in Slack, through the API or on the command line),
  runs out of time, or is closed because the record changed, the message says so and
  its buttons go away.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import hmac
import json
import logging
import re
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from typing import Any

import httpx

from honeyguide.actions import ApprovalRequest, ApprovalStatus, ApprovalStore
from honeyguide.core import DEFAULT_TENANT
from honeyguide.core.actions import ActionDiff
from honeyguide.core.errors import ConfigurationError
from honeyguide.core.scope import Principal

from .webhooks import Delivery, recent_timestamp, same_text

__all__ = ["SlackApprovals", "slack_signature"]

log = logging.getLogger("honeyguide.server.slack")

APPROVE = "honeyguide_approve"
REJECT = "honeyguide_reject"
# Slack refuses a message whose section has more than 3,000 characters, or whose blocks have
# more than some 13,000 together, and then nobody would be asked.
_SECTION_LIMIT = 2900
_CHANGE_SECTIONS = 3
_NOTE_LIMIT = 1000
_TITLE_LIMIT = 300
_VALUE_LIMIT = 300


def slack_signature(signing_secret: str, timestamp: str, body: bytes) -> str:
    """The ``X-Slack-Signature`` Slack sends with ``body`` at ``timestamp``."""
    base = b"v0:" + timestamp.encode() + b":" + body
    return "v0=" + hmac.new(signing_secret.encode(), base, hashlib.sha256).hexdigest()


class SlackError(Exception):
    """Slack refused a call. ``code`` is Slack's error, such as ``channel_not_found``."""

    def __init__(self, code: str, status: int | None = None) -> None:
        super().__init__(f"Slack answered {code}")
        self.code = code
        self.status = status


@dataclass(frozen=True)
class SlackApprovals:
    """Ask for approvals in a Slack channel. See the module for how to set it up.

    * ``channel``: the channel id, such as ``C0123456789``.
    * ``tenant``: whose requests go to this channel. One :class:`SlackApprovals` per
      tenant and channel; a service can have several.
    * ``people``: Slack user ids and the principals they decide as.
    * ``resolve``: for a directory lookup instead: an async function from a Slack user id
      to a principal, or ``None`` for someone who may not decide. It is asked when
      ``people`` does not know the user.
    """

    token: str = field(repr=False)
    signing_secret: str = field(repr=False)
    channel: str
    tenant: str = DEFAULT_TENANT
    people: Mapping[str, Principal] = field(default_factory=dict)
    resolve: Callable[[str], Awaitable[Principal | None]] | None = None
    name: str | None = None
    timeout: float = 10.0
    api_url: str = "https://slack.com/api"
    client: httpx.AsyncClient | None = field(default=None, repr=False, compare=False)

    def __post_init__(self) -> None:
        if not self.token or not self.signing_secret or not self.channel:
            raise ConfigurationError("SlackApprovals needs a bot token, a signing secret and a channel")
        object.__setattr__(self, "people", dict(self.people))

    # -- as a target of the dispatcher ------------------------------------------------------

    @property
    def id(self) -> str:
        return self.name or f"slack:{self.tenant}:{self.channel}"

    def wants(self, event_type: str, tenant_id: str) -> bool:
        return tenant_id == self.tenant and event_type.startswith("approval.")

    async def deliver(self, delivery: Delivery) -> tuple[int | None, str | None]:
        """Post the message for a new request, or update it once the request is closed."""
        approval_id = str(delivery.body.get("data", {}).get("approval_id", ""))
        request = await ApprovalStore(delivery.db, delivery.clock).find(approval_id)
        if request is None:
            return 200, None
        client = self.client or delivery.client
        posted = await self._message_of(delivery, approval_id)
        try:
            if delivery.type == "approval.requested":
                if posted is not None:
                    return 200, None  # posted by an earlier attempt
                answer = await self.call(
                    client, "chat.postMessage", {"channel": self.channel, **self.render(request)}
                )
                await delivery.db.execute(
                    "INSERT INTO hg_slack_messages (approval_id, channel, ts, posted_at) "
                    "VALUES (:approval_id, :channel, :ts, :now) ON CONFLICT (approval_id, channel) DO NOTHING",
                    {
                        "approval_id": approval_id,
                        "channel": str(answer.get("channel") or self.channel),
                        "ts": str(answer["ts"]),
                        "now": delivery.clock.now(),
                    },
                )
                return 200, None
            if posted is None:
                return 200, None  # nothing was posted for it, so there is nothing to update
            channel, ts = posted
            await self.call(client, "chat.update", {"channel": channel, "ts": ts, **self.render(request)})
        except SlackError as exc:
            if exc.code in ("message_not_found", "cant_update_message", "edit_window_closed"):
                log.info("the Slack message of %s cannot be updated: %s", approval_id, exc.code)
                return 200, None
            return exc.status, str(exc)
        except httpx.HTTPError as exc:
            return None, f"{type(exc).__name__}: {exc}"[:300]
        return 200, None

    async def _message_of(self, delivery: Delivery, approval_id: str) -> tuple[str, str] | None:
        row = await delivery.db.fetch_one(
            "SELECT channel, ts FROM hg_slack_messages WHERE approval_id = :approval_id AND channel = :channel",
            {"approval_id": approval_id, "channel": self.channel},
        )
        return (str(row["channel"]), str(row["ts"])) if row is not None else None

    # -- Slack's API ------------------------------------------------------------------------

    async def call(
        self, client: httpx.AsyncClient, method: str, payload: Mapping[str, Any]
    ) -> dict[str, Any]:
        """Call a method of Slack's Web API with the bot token."""
        response = await client.post(
            f"{self.api_url.rstrip('/')}/{method}",
            json=dict(payload),
            headers={
                "authorization": f"Bearer {self.token}",
                "content-type": "application/json; charset=utf-8",
            },
            timeout=self.timeout,
        )
        if response.status_code == 429:
            raise SlackError("ratelimited", 429)
        if response.status_code >= 400:
            raise SlackError(f"HTTP {response.status_code}", response.status_code)
        try:
            answer = response.json()
        except ValueError as exc:
            raise SlackError("a body that is not JSON", response.status_code) from exc
        if not isinstance(answer, dict) or not answer.get("ok"):
            code = str(answer.get("error") if isinstance(answer, dict) else "") or "an error"
            raise SlackError(code, response.status_code)
        return answer

    # -- people ---------------------------------------------------------------------------------

    def verify(self, body: bytes, *, timestamp: str, signature: str, now: float | None = None) -> bool:
        """Whether a request came from Slack: the signature matches and it is recent."""
        if recent_timestamp(timestamp, tolerance=300, now=now) is None:
            return False
        return same_text(slack_signature(self.signing_secret, timestamp, body), signature)

    async def principal(self, user_id: str) -> Principal | None:
        """Whom a Slack user decides as, or ``None`` when they may not decide."""
        known = self.people.get(user_id)
        if known is not None:
            return known
        if self.resolve is not None:
            return await self.resolve(user_id)
        return None

    def mention(self, principal_id: str) -> str:
        """A Slack mention of a principal when ``people`` names it, otherwise its id."""
        for user_id, principal in self.people.items():
            if principal.id == principal_id:
                return f"<@{user_id}>"
        return _escape(principal_id)

    # -- the message ----------------------------------------------------------------------------

    def render(self, request: ApprovalRequest) -> dict[str, Any]:
        """The ``text`` and ``blocks`` of the message for a request, as it stands."""
        risk = getattr(request.risk, "name", str(request.risk)).lower()
        pending = request.status is ApprovalStatus.PENDING
        title = {
            ApprovalStatus.PENDING: "Approval needed",
            ApprovalStatus.APPROVED: "Approved",
            ApprovalStatus.REJECTED: "Rejected",
            ApprovalStatus.EXPIRED: "Expired",
            ApprovalStatus.VOID: "No longer needed",
        }[request.status]
        summary = _cut(_escape(_one_line(request.summary or request.action)), _TITLE_LIMIT)
        blocks: list[dict[str, Any]] = [
            {"type": "header", "text": {"type": "plain_text", "text": title}},
            {"type": "section", "text": _mrkdwn(f"*{summary}*")},
            {
                "type": "section",
                "fields": [
                    _mrkdwn(f"*Action*\n{_escape(request.action)}"),
                    _mrkdwn(f"*Risk*\n{risk}"),
                    _mrkdwn(f"*Run*\n{_escape(request.run_id or 'none')}"),
                    _mrkdwn(f"*Approvals*\n{request.approvals} of {request.required}"),
                ],
            },
        ]
        if request.reasons:
            reasons = "\n".join(f"• {_escape(_one_line(reason))}" for reason in request.reasons)
            why = _cut(f"*Why a person decides*\n{reasons}", _NOTE_LIMIT)
            blocks.append({"type": "section", "text": _mrkdwn(why)})
        blocks.extend({"type": "section", "text": _mrkdwn(text)} for text in _change(request))
        if request.rationale:
            reason = f"The agent's reason, not checked: {_escape(_one_line(request.rationale))}"
            blocks.append({"type": "context", "elements": [_mrkdwn(_cut(reason, _NOTE_LIMIT))]})
        votes = [
            f"{'Approved' if vote.decision == 'approve' else 'Rejected'} by {self.mention(vote.approver)}"
            + (f": {_cut(_escape(_one_line(vote.comment)), _VALUE_LIMIT)}" if vote.comment else "")
            for vote in request.decisions
        ]
        if pending:
            value = json.dumps({"approval_id": request.approval_id, "diff_hash": request.diff_hash})
            blocks.append(
                {
                    "type": "actions",
                    "block_id": "honeyguide_decision",
                    "elements": [
                        {
                            "type": "button",
                            "action_id": APPROVE,
                            "style": "primary",
                            "text": {"type": "plain_text", "text": "Approve"},
                            "value": value,
                        },
                        {
                            "type": "button",
                            "action_id": REJECT,
                            "style": "danger",
                            "text": {"type": "plain_text", "text": "Reject"},
                            "value": value,
                        },
                    ],
                }
            )
        footer = [*votes]
        if request.status is ApprovalStatus.EXPIRED:
            footer.append("Nobody decided in time, so the change is not made.")
        elif request.status is ApprovalStatus.VOID:
            footer.append("The record changed, so this change no longer applies.")
        elif pending and request.expires_at is not None:
            footer.append(f"Decide by {_date(request.expires_at)}.")
        footer.append(f"Request {_escape(request.approval_id)}")
        blocks.append({"type": "context", "elements": [_mrkdwn(_cut(" · ".join(footer), _NOTE_LIMIT))]})
        return {"text": f"{title}: {summary}", "blocks": blocks}


def _mrkdwn(text: str) -> dict[str, Any]:
    return {"type": "mrkdwn", "text": text}


def _escape(text: str) -> str:
    """Text as Slack shows it literally: no links, mentions or channel-wide pings."""
    return str(text).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _one_line(text: str) -> str:
    """Text with its line breaks shown as ``⏎``, so that no value looks like a line of the message."""
    return " ⏎ ".join(str(text).splitlines())


def _cut(text: str, limit: int) -> str:
    """Escaped text of at most ``limit`` characters, not cut in the middle of an escape."""
    if len(text) <= limit:
        return text
    return re.sub(r"&\w*$", "", text[: limit - 1]) + "…"


def _text(value: Any) -> str:
    return value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, default=str)


def _shown(value: Any) -> str:
    text = _text(value)
    if len(text) <= _VALUE_LIMIT:
        return _escape(_one_line(text))
    return (
        f"{_escape(_one_line(text[:_VALUE_LIMIT]))}… (the first {_VALUE_LIMIT} of {len(text):,} characters)"
    )


def _change(request: ApprovalRequest) -> list[str]:
    """The exact change, line by line, as the text of one section or more.

    When some of it does not fit, the last section says so: nobody should approve a change
    in the belief that they saw all of it.
    """
    diff = request.diff
    if diff.operation == "several":
        lines = [f"{len(diff.parts)} writes in {_escape(diff.connector)}, made in this order:"]
        for number, part in enumerate(diff.parts, 1):
            lines.extend(_write(part, f"{number}. ", ""))
    else:
        lines = _write(diff, "", f" in {_escape(diff.connector)}")
    sections = ["*The change*"]
    fitted = 0
    for line in lines:
        if len(sections[-1]) + 1 + len(line) <= _SECTION_LIMIT:
            sections[-1] += f"\n{line}"
        elif len(sections) < _CHANGE_SECTIONS:
            sections.append(_cut(line, _SECTION_LIMIT))
        else:
            break
        fitted += 1
    values = [
        value
        for part in diff.each_write()
        for change in part.changes
        for value in (change.before, change.after)
    ]
    missing = ""
    if fitted < len(lines):
        missing = f"{len(lines) - fitted} more lines of the change do not fit in this message."
    elif any(len(_text(value)) > _VALUE_LIMIT for value in values) or max(map(len, lines)) > _SECTION_LIMIT:
        missing = "Part of the change is cut short in this message."
    if missing:
        sections.append(
            f"*{missing}* See all of it before you decide, on the approvals page or with "
            f"`honeyguide approvals show {_escape(request.approval_id)}`."
        )
    return sections


def _write(diff: ActionDiff, number: str, where: str) -> list[str]:
    target = f"{diff.object_type} {diff.record_id}" if diff.record_id else diff.object_type
    note = ""
    if diff.operation == "delete" and diff.record_version is None:
        note = " (already gone)"
    elif diff.operation == "update" and not diff.changes:
        note = " (already holds these values)"
    lines = [f"{number}{diff.operation} {_escape(target)}{where}{note}"]
    for change in diff.changes:
        if diff.operation == "update":
            lines.append(f"• {_escape(change.field)}: {_shown(change.before)} → {_shown(change.after)}")
        elif diff.operation == "delete":
            lines.append(f"• {_escape(change.field)}: {_shown(change.before)} (deleted)")
        else:
            lines.append(f"• {_escape(change.field)}: {_shown(change.after)}")
    return lines


def _date(timestamp: float) -> str:
    fallback = dt.datetime.fromtimestamp(timestamp, dt.UTC).strftime("%Y-%m-%d %H:%M UTC")
    return f"<!date^{int(timestamp)}^{{date_short_pretty}} at {{time}}|{fallback}>"
