"""Notifications to other systems when a run ends or an approval is asked for or decided.

A :class:`WebhookDispatcher` finds what happened by reading the database, so it sees the
runs and approvals of every worker process, wherever it runs. It records each
notification before sending it and sends it again until the receiver accepts it, so a
receiver can get one twice, but no notification is lost when a process stops. Receivers
should use the event id to recognise a repeat.

Each request is a ``POST`` of a JSON body::

    {"id": "evt_...", "type": "run.completed", "created_at": 1766188800.0, "tenant_id": "acme", "data": {...}}

with these headers:

* ``Honeyguide-Event-Id`` and ``Honeyguide-Event-Type``: the body's ``id`` and ``type``.
* ``Honeyguide-Timestamp``: when the request was signed, in whole seconds since 1970.
* ``Honeyguide-Signature``: ``v1=`` and the hex HMAC-SHA256 of ``"{timestamp}.{body}"``
  with the webhook's secret. :func:`verify_signature` checks it.

Event types:

* ``run.completed``, ``run.failed``, ``run.stopped``, ``run.escalated`` and
  ``run.cancelled``: a run ended. ``data`` holds the run's id, tenant, workflow, status,
  result, error, usage, tags and times. Only runs in ``live`` mode are reported.
* ``approval.requested``: a person is asked to approve a change. ``data`` holds the
  request's id, action, summary, risk, the run it belongs to, who may approve, how many
  must, and when it expires. It does not hold the change itself: fetch the request from
  the API to show it.
* ``approval.approved``, ``approval.rejected``, ``approval.expired`` and
  ``approval.void``: a request was decided, ran out of time, or was closed because the
  record changed.

Events from before the dispatcher first ran are not sent.
"""

from __future__ import annotations

import asyncio
import contextlib
import datetime as dt
import fnmatch
import hashlib
import hmac
import json
import logging
import time
from collections import Counter
from collections.abc import Awaitable, Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Protocol, runtime_checkable
from urllib.parse import urlsplit

import httpx
from pydantic import BaseModel, ConfigDict

from honeyguide.core.canonical import from_json, to_json, to_jsonable
from honeyguide.core.clock import Clock, SystemClock
from honeyguide.core.db import Database, expand_in, migrate
from honeyguide.core.errors import ConfigurationError, NotFoundError
from honeyguide.runtime.retention import seconds_of
from honeyguide.runtime.store import RunStore

from .schema import SERVER_MIGRATIONS

__all__ = [
    "EVENT_TYPES",
    "Delivery",
    "DeliveryPruneReport",
    "DeliveryRefused",
    "Target",
    "Webhook",
    "WebhookDispatcher",
    "WebhookTick",
    "sign_payload",
    "verify_signature",
]

log = logging.getLogger("honeyguide.server.webhooks")

RUN_EVENTS = ("run.completed", "run.failed", "run.stopped", "run.escalated", "run.cancelled")
APPROVAL_EVENTS = (
    "approval.requested",
    "approval.approved",
    "approval.rejected",
    "approval.expired",
    "approval.void",
)
EVENT_TYPES = (*RUN_EVENTS, *APPROVAL_EVENTS)
"""Every event type a webhook can be sent."""

_ENDED = ("completed", "failed", "stopped", "escalated", "cancelled")
_DECIDED = ("approved", "rejected", "expired", "void")
_RETRY_SCHEDULE = (5.0, 30.0, 120.0, 600.0, 1800.0, 3600.0)
_CLAIM_SLACK = 30.0
"""How much longer than a target's ``timeout`` a delivery stays claimed, in seconds."""


# -- signatures ----------------------------------------------------------------------------------


def sign_payload(secret: str, timestamp: int, body: bytes) -> str:
    """The ``Honeyguide-Signature`` header for ``body`` signed at ``timestamp``."""
    mac = hmac.new(secret.encode(), str(int(timestamp)).encode() + b"." + body, hashlib.sha256)
    return f"v1={mac.hexdigest()}"


def verify_signature(
    secret: str,
    body: bytes,
    *,
    signature: str,
    timestamp: str | int,
    tolerance: float = 300.0,
    now: float | None = None,
) -> bool:
    """Check a webhook request: the signature matches and the request is recent.

    ``signature`` and ``timestamp`` are the ``Honeyguide-Signature`` and
    ``Honeyguide-Timestamp`` headers, ``body`` the raw request body. A request signed more
    than ``tolerance`` seconds away from ``now`` is refused, so a recorded request cannot
    be played back later.
    """
    signed_at = recent_timestamp(timestamp, tolerance=tolerance, now=now)
    return signed_at is not None and same_text(sign_payload(secret, signed_at, body), signature.strip())


def recent_timestamp(timestamp: str | int, *, tolerance: float, now: float | None) -> int | None:
    """The whole seconds of a request's timestamp header, or ``None`` unless it is recent."""
    try:
        signed_at = int(timestamp)
        age = abs((time.time() if now is None else now) - signed_at)
    except (TypeError, ValueError, OverflowError):  # not a number, or one no clock ever shows
        return None
    return signed_at if age <= tolerance else None


def same_text(expected: str, given: str) -> bool:
    """Compare a secret text in constant time. ``given`` is from outside and can hold anything."""
    return hmac.compare_digest(expected.encode(), given.encode("utf-8", "replace"))


# -- targets -------------------------------------------------------------------------------------


class DeliveryRefused(Exception):
    """Raised by a target when trying again cannot help. The delivery is given up at once.

    For example, a collector that answers 400 to a trace will answer 400 every time.
    """

    def __init__(self, problem: str, status: int | None = None) -> None:
        super().__init__(problem)
        self.status = status


@dataclass(frozen=True)
class Delivery:
    """One event on its way to one target, with what the target needs to send it."""

    event_id: str
    type: str
    body: dict[str, Any]
    """The event: ``id``, ``type``, ``created_at``, ``tenant_id`` and ``data``."""
    attempt: int
    db: Database
    clock: Clock
    client: httpx.AsyncClient


@runtime_checkable
class Target(Protocol):
    """Where a dispatcher sends events: a :class:`Webhook`, or a chat channel such as
    :class:`~honeyguide.server.SlackApprovals`."""

    @property
    def id(self) -> str:
        """The name deliveries are recorded under. Each target of a dispatcher needs its own."""
        ...

    @property
    def timeout(self) -> float:
        """Seconds one attempt may take."""
        ...

    def wants(self, event_type: str, tenant_id: str) -> bool:
        """Whether this target is sent events of this type and tenant."""
        ...

    async def deliver(self, delivery: Delivery) -> tuple[int | None, str | None]:
        """Send one event. Returns the status the receiver answered, and what went wrong,
        or ``None`` when it was accepted. A problem means the delivery is tried again."""
        ...


# -- configuration -------------------------------------------------------------------------------


@dataclass(frozen=True)
class Webhook:
    """An address that is told about runs and approvals.

    ::

        Webhook(
            "https://ops.example.com/honeyguide",
            secret=os.environ["WEBHOOK_SECRET"],
            events=["run.failed", "approval.*"],
        )

    * ``secret`` signs every request, so the receiver can tell it came from you.
    * ``events``: the event types to send, by name or with a wildcard such as ``run.*``.
      All of them when not given.
    * ``tenants``: only events of these tenants. All tenants when not given.
    * ``name``: a stable name for the webhook. The deliveries are recorded under it, so
      changing the URL of a named webhook keeps its unsent deliveries. Without a name, the
      URL is the name.
    * ``headers``: added to every request, for a receiver that wants a key of its own.
    """

    url: str
    secret: str = field(repr=False)
    events: Collection[str] | None = None
    tenants: Collection[str] | None = None
    name: str | None = None
    timeout: float = 10.0
    headers: Mapping[str, str] = field(default_factory=dict, repr=False)

    def __post_init__(self) -> None:
        parts = urlsplit(self.url)
        if parts.scheme not in ("http", "https") or not parts.netloc:
            raise ConfigurationError(f"a webhook needs an http or https URL, not {self.url!r}")
        if len(self.secret) < 16:
            raise ConfigurationError("a webhook secret needs at least 16 characters")
        if self.events is not None:
            patterns = frozenset(self.events)
            unknown = [p for p in patterns if not any(fnmatch.fnmatchcase(t, p) for t in EVENT_TYPES)]
            if unknown:
                raise ConfigurationError(
                    f"unknown webhook event {sorted(unknown)[0]!r}; the events are {', '.join(EVENT_TYPES)}"
                )
            object.__setattr__(self, "events", patterns)
        if self.tenants is not None:
            object.__setattr__(self, "tenants", frozenset(self.tenants))
        object.__setattr__(self, "headers", dict(self.headers))

    @property
    def id(self) -> str:
        """The name deliveries are recorded under."""
        return self.name or "url:" + hashlib.sha256(self.url.encode()).hexdigest()[:24]

    def wants(self, event_type: str, tenant_id: str) -> bool:
        """Whether this webhook is sent events of this type and tenant."""
        if self.tenants is not None and tenant_id not in self.tenants:
            return False
        return self.events is None or any(fnmatch.fnmatchcase(event_type, p) for p in self.events)

    async def deliver(self, delivery: Delivery) -> tuple[int | None, str | None]:
        """``POST`` the event, signed. Any 2xx answer counts as accepted."""
        body = json.dumps(delivery.body, separators=(",", ":"), ensure_ascii=False).encode()
        timestamp = int(delivery.clock.now())
        headers = {
            **self.headers,
            "content-type": "application/json",
            "user-agent": "honeyguide-webhooks",
            "honeyguide-event-id": delivery.event_id,
            "honeyguide-event-type": delivery.type,
            "honeyguide-timestamp": str(timestamp),
            "honeyguide-signature": sign_payload(self.secret, timestamp, body),
        }
        try:
            response = await delivery.client.post(
                self.url, content=body, headers=headers, timeout=self.timeout
            )
        except httpx.HTTPError as exc:
            return None, f"{type(exc).__name__}: {exc}"[:300]
        if 200 <= response.status_code < 300:
            return response.status_code, None
        return response.status_code, f"the receiver answered {response.status_code}"


@dataclass(frozen=True)
class WebhookTick:
    """What one round of the dispatcher did."""

    found: int = 0
    """Events found since the last round, before filtering by webhook."""
    queued: int = 0
    """Deliveries recorded for sending."""
    delivered: int = 0
    retrying: int = 0
    """Deliveries that failed and will be tried again."""
    failed: int = 0
    """Deliveries given up on after the last attempt."""


@dataclass(frozen=True)
class _Event:
    id: str
    type: str
    tenant_id: str
    created_at: float
    data: dict[str, Any]

    def body(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "type": self.type,
            "created_at": self.created_at,
            "tenant_id": self.tenant_id,
            "data": self.data,
        }


@dataclass(frozen=True)
class _Found:
    """Something a scan found: when it happened, its event id, and how to build the event."""

    at: float
    key: str
    make: Callable[[], Awaitable[_Event | None]]


def _event_id(*parts: object) -> str:
    return "evt_" + hashlib.sha256(":".join(repr(part) for part in parts).encode()).hexdigest()[:32]


_Scan = Callable[[float, float | None, int | None], Awaitable[list[_Found]]]


async def _nothing() -> _Event | None:
    return None


# -- the dispatcher ------------------------------------------------------------------------------


class DeliveryPruneReport(BaseModel):
    """What a prune of the delivery records deleted, or with ``dry_run`` would delete."""

    model_config = ConfigDict(frozen=True)

    cutoff: float
    """Deliveries made before this moment (seconds since the epoch) were pruned."""
    dry_run: bool = False
    """Whether nothing was deleted and the counts say what would be."""
    deliveries: int = 0
    """Webhook and Slack deliveries deleted."""
    slack_messages: int = 0
    """Records of posted Slack messages deleted."""


class WebhookDispatcher:
    """Finds what happened and sends it to webhooks and other targets.

    ::

        dispatcher = WebhookDispatcher(db, [Webhook(url, secret=secret)])
        await dispatcher.migrate()
        await dispatcher.run()  # until cancelled

    :func:`~honeyguide.server.api_app` runs one for the webhooks it is given. Any number
    of dispatchers can share a database: each delivery is claimed by one of them at a time.
    Each target keeps its own place in the scans, so dispatchers that send to different
    targets miss nothing for each other, and a target added later starts from its first
    round without moving the others. The targets are sent to side by side, each in the
    order things happened, so one that is slow or down does not hold up the others.

    * ``poll_interval``: seconds between rounds.
    * ``lookback``: how far before the last position each round looks again, in seconds,
      for a run whose end was committed late. Repeats are recognised and not sent again.
    * ``retry_schedule``: seconds to wait after each failed attempt; the last value repeats.
      A delivery is given up after ``max_attempts`` attempts, about a day with the
      defaults.
    """

    def __init__(
        self,
        db: Database,
        targets: Sequence[Target],
        *,
        clock: Clock | None = None,
        client: httpx.AsyncClient | None = None,
        poll_interval: float = 1.0,
        lookback: float = 5.0,
        retry_schedule: Sequence[float] = _RETRY_SCHEDULE,
        max_attempts: int = 25,
        batch_size: int = 100,
    ) -> None:
        ids = [target.id for target in targets]
        if len(set(ids)) != len(ids):
            raise ConfigurationError("two webhooks have the same name or URL; give each a different name")
        if not retry_schedule or max_attempts < 1:
            raise ConfigurationError("a webhook dispatcher needs a retry schedule and at least one attempt")
        self.db = db
        self.targets = list(targets)
        self.clock: Clock = clock or SystemClock()
        self.poll_interval = poll_interval
        self.lookback = lookback
        self.retry_schedule = tuple(float(seconds) for seconds in retry_schedule)
        self.max_attempts = max_attempts
        self.batch_size = batch_size
        self._owns_client = client is None
        self._client = client or httpx.AsyncClient(follow_redirects=False)
        self._runs = RunStore(db, self.clock)
        self._seen: dict[str, dict[str, float]] = {}
        self._approvals_table = False

    async def migrate(self) -> None:
        """Create the delivery tables, and the indexes the scans use.

        The approval indexes are added only where the action plane's tables exist.
        """
        from honeyguide.actions import ACTION_MIGRATIONS
        from honeyguide.core import CORE_MIGRATIONS
        from honeyguide.runtime import RUNTIME_MIGRATIONS

        sets = [CORE_MIGRATIONS, RUNTIME_MIGRATIONS, SERVER_MIGRATIONS]
        if await self._has_approvals():
            sets.append(ACTION_MIGRATIONS)
        await migrate(self.db, *sets)

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.aclose()

    async def run(self, *, stop: asyncio.Event | None = None) -> None:
        """Dispatch until cancelled or until ``stop`` is set.

        A target still busy with an earlier round goes on with it while new events are
        recorded and sent to the others. When ``stop`` is set, an attempt under way is
        finished and no other is started.
        """
        stopping = stop if stop is not None else asyncio.Event()
        sending: dict[str, asyncio.Task[None]] = {}
        more = False
        try:
            while not stopping.is_set():
                try:
                    _, _, more = await self._collect_batch(look_back=not more)
                except Exception:
                    more = False
                    log.exception("looking for new events failed; trying again")
                for target in self.targets:
                    busy = sending.get(target.id)
                    if busy is None or busy.done():
                        sending[target.id] = asyncio.create_task(self._send_round(target, stopping))
                if not more:
                    with contextlib.suppress(TimeoutError):
                        await asyncio.wait_for(stopping.wait(), self.poll_interval)
        except BaseException:
            for task in sending.values():
                task.cancel()
            raise
        finally:
            await asyncio.gather(*sending.values(), return_exceptions=True)

    async def _send_round(self, target: Target, stop: asyncio.Event) -> None:
        try:
            await self._send_due(target, stop)
        except Exception:
            log.exception("sending to %s failed; trying again", target.id)

    async def tick(self) -> WebhookTick:
        """One round: record what happened since the last round, then send what is due."""
        found, queued = await self.collect()
        delivered, retrying, failed = await self.deliver()
        return WebhookTick(found=found, queued=queued, delivered=delivered, retrying=retrying, failed=failed)

    # -- finding events ----------------------------------------------------------------------

    async def collect(self) -> tuple[int, int]:
        """Record a delivery for every new event a webhook wants. Returns (events, deliveries)."""
        events, queued, more = await self._collect_batch()
        while more:
            found, recorded, more = await self._collect_batch(look_back=False)
            events += found
            queued += recorded
        return events, queued

    async def _collect_batch(self, *, look_back: bool = True) -> tuple[int, int, bool]:
        """Record up to a batch of new events of each source, the oldest first.

        ``look_back`` also looks again at the moments before the last position, which a batch
        that follows another at once has no need of. Returns how many events and deliveries
        were recorded, and whether there are more to find.
        """
        if not self.targets:
            return 0, 0, False
        sources: dict[str, _Scan] = {"runs": self._ended_runs}
        if await self._has_approvals():
            sources["approvals.requested"] = self._requested
            sources["approvals.decided"] = self._decided
        events = queued = 0
        more = False
        for source, between in sources.items():
            found, recorded, full = await self._scan(source, between, look_back=look_back)
            events += found
            queued += recorded
            more = more or full
        return events, queued, more

    async def _has_approvals(self) -> bool:
        """Whether the database has the action plane's approval table.

        Looked up until it is there: the application may create it after the dispatcher starts.
        """
        if not self._approvals_table:
            self._approvals_table = await self.db.has_table("hg_approvals")
        return self._approvals_table

    async def _scan(self, source: str, between: _Scan, *, look_back: bool) -> tuple[int, int, bool]:
        """Record a batch of the new events of one source. Returns what ``_collect_batch`` does.

        Each target has its own place in the source. The scan starts from the place of the
        target furthest behind, and moves every target's place forward to where it ended.
        The deliveries and the places are written in one transaction, so a round that fails
        halfway is done again and loses nothing.
        """
        places = await self._places(source)
        now = self.clock.now()
        for hook in self.targets:
            if hook.id not in places:
                # A target's first round starts from now: what happened before is not sent to it.
                places[hook.id] = await self._start(source, hook.id, now)
        # Each target looks again at its last moments, for writes committed after a later
        # one, but never before its first round.
        since = {
            hook.id: max(places[hook.id][0] - self.lookback, places[hook.id][1]) for hook in self.targets
        }
        position = min(places[hook.id][0] for hook in self.targets)
        again = await between(min(since.values()), position, None) if look_back else []
        batch = await between(position, None, self.batch_size)
        full = len(batch) >= self.batch_size
        if full:
            # The next batch starts after this one's last moment, so everything of that moment is in it.
            batch = await between(position, batch[-1].at, None)
        seen = dict(self._seen.get(source, {}))
        events = 0
        deliveries: list[dict[str, Any]] = []
        newest = position
        for item in (*again, *batch):
            newest = max(newest, item.at)
            if item.key in seen:
                continue
            seen[item.key] = item.at
            targets = [hook for hook in self.targets if item.at > since[hook.id]]
            event = await self._event(item) if targets else None
            if event is None:
                continue
            events += 1
            deliveries.extend(
                {
                    "webhook_id": hook.id,
                    "event_id": event.id,
                    "tenant_id": event.tenant_id,
                    "type": event.type,
                    "payload": to_json(event.body()),
                    # Due at once, and sent in the order things happened.
                    "due": min(event.created_at, now),
                    "now": now,
                }
                for hook in targets
                if hook.wants(event.type, event.tenant_id)
            )
        # Every dispatcher writes in the same order, so that two of them cannot wait for each other.
        deliveries.sort(key=lambda row: (row["webhook_id"], row["event_id"]))
        async with self.db.transaction():
            recorded = await self.db.fetch_many(
                """
                INSERT INTO hg_webhook_deliveries
                    (webhook_id, event_id, tenant_id, type, payload, next_attempt_at, created_at)
                VALUES (:webhook_id, :event_id, :tenant_id, :type, :payload, :due, :now)
                ON CONFLICT (webhook_id, event_id) DO NOTHING RETURNING event_id
                """,
                deliveries,
            )
            for target_id in sorted(places.keys() & since.keys()):
                if newest > places[target_id][0]:
                    await self._move(source, target_id, newest)
        horizon = newest - self.lookback
        self._seen[source] = {key: at for key, at in seen.items() if at >= horizon}
        return events, len(recorded), full

    async def _event(self, item: _Found) -> _Event | None:
        """The event for something a scan found.

        One that cannot be put together is logged and left out: it would hold up every event
        after it for ever. A database that is down is no such case, and the round is done again.
        """
        try:
            return await item.make()
        except Exception as exc:
            if self.db.is_outage(exc):
                raise
            log.exception("the event %s cannot be put together, so it is not sent", item.key)
            return None

    async def _places(self, source: str) -> dict[str, tuple[float, float]]:
        """Where each target's scan of a source stands, and where its first round began."""
        names = {f"{source}@{hook.id}": hook.id for hook in self.targets}
        clause, params = expand_in("source", list(names))
        rows = await self.db.fetch_all(
            f"SELECT source, position, floor FROM hg_webhook_cursors WHERE source IN ({clause})",  # noqa: S608
            params,
        )
        return {names[row["source"]]: (float(row["position"]), float(row["floor"])) for row in rows}

    async def _start(self, source: str, target_id: str, now: float) -> tuple[float, float]:
        """Give a target a place in a source, starting now, unless another dispatcher just did."""
        key = f"{source}@{target_id}"
        await self.db.execute(
            "INSERT INTO hg_webhook_cursors (source, position, floor) VALUES (:source, :now, :now) "
            "ON CONFLICT (source) DO NOTHING",
            {"source": key, "now": now},
        )
        row = await self.db.fetch_one(
            "SELECT position, floor FROM hg_webhook_cursors WHERE source = :source", {"source": key}
        )
        return (float(row["position"]), float(row["floor"])) if row is not None else (now, now)

    async def _move(self, source: str, target_id: str, position: float) -> None:
        await self.db.execute(
            "UPDATE hg_webhook_cursors SET position = :position WHERE source = :source AND position < :position",
            {"source": f"{source}@{target_id}", "position": position},
        )

    @staticmethod
    def _window(
        column: str, after: float, upto: float | None, limit: int | None
    ) -> tuple[str, dict[str, Any]]:
        clauses = [f"{column} > :after"]
        params: dict[str, Any] = {"after": after}
        if upto is not None:
            clauses.append(f"{column} <= :upto")
            params["upto"] = upto
        sql = " AND ".join(clauses) + f" ORDER BY {column}"
        if limit is not None:
            sql += " LIMIT :limit"
            params["limit"] = limit
        return sql, params

    async def _ended_runs(self, after: float, upto: float | None, limit: int | None) -> list[_Found]:
        where, params = self._window("ended_at", after, upto, limit)
        rows = await self.db.fetch_all(
            f"SELECT run_id, status, mode, ended_at FROM hg_runs WHERE {where}",  # noqa: S608
            params,
        )
        found: list[_Found] = []
        for row in rows:
            ended_at = float(row["ended_at"])
            if row["status"] not in _ENDED or row["mode"] != "live":
                # Not reported, but it still moves the position forward.
                found.append(_Found(ended_at, f"skip:{row['run_id']}:{ended_at!r}", _nothing))
                continue
            event_id = _event_id("run", row["run_id"], row["status"], ended_at)
            found.append(
                _Found(
                    ended_at,
                    event_id,
                    self._run_event(event_id, str(row["run_id"]), str(row["status"]), ended_at),
                )
            )
        return found

    def _run_event(
        self, event_id: str, run_id: str, status: str, at: float
    ) -> Callable[[], Awaitable[_Event | None]]:
        async def make() -> _Event | None:
            try:
                record = (await self._runs.get_run(run_id)).record
            except NotFoundError:
                return None
            data = {
                "run_id": record.run_id,
                "tenant_id": record.tenant_id,
                "workflow": record.workflow,
                "workflow_version": record.workflow_version,
                "status": status,
                "mode": record.mode,
                "result": record.result,
                "error": record.error,
                "usage": record.usage.model_dump(mode="json"),
                "tags": record.tags,
                "parent_run_id": record.parent_run_id,
                "created_at": record.created_at,
                "started_at": record.started_at,
                "ended_at": record.ended_at,
            }
            return _Event(event_id, f"run.{status}", record.tenant_id, at, to_jsonable(data))

        return make

    async def _requested(self, after: float, upto: float | None, limit: int | None) -> list[_Found]:
        where, params = self._window("requested_at", after, upto, limit)
        rows = await self.db.fetch_all(
            f"SELECT approval_id, requested_at FROM hg_approvals WHERE {where}",  # noqa: S608
            params,
        )
        return [
            _Found(
                float(row["requested_at"]),
                _event_id("approval", row["approval_id"], "requested"),
                self._approval_event(str(row["approval_id"]), "requested", float(row["requested_at"])),
            )
            for row in rows
        ]

    async def _decided(self, after: float, upto: float | None, limit: int | None) -> list[_Found]:
        where, params = self._window("decided_at", after, upto, limit)
        rows = await self.db.fetch_all(
            f"SELECT approval_id, status, decided_at FROM hg_approvals WHERE {where}",  # noqa: S608
            params,
        )
        found: list[_Found] = []
        for row in rows:
            decided_at = float(row["decided_at"])
            status = str(row["status"])
            if status not in _DECIDED:
                found.append(_Found(decided_at, f"skip:{row['approval_id']}:{status}", _nothing))
                continue
            found.append(
                _Found(
                    decided_at,
                    _event_id("approval", row["approval_id"], status),
                    self._approval_event(str(row["approval_id"]), status, decided_at),
                )
            )
        return found

    def _approval_event(
        self, approval_id: str, kind: str, at: float
    ) -> Callable[[], Awaitable[_Event | None]]:
        async def make() -> _Event | None:
            from honeyguide.actions import ApprovalStore

            request = await ApprovalStore(self.db, self.clock).find(approval_id)
            if request is None:
                return None
            data = {
                "approval_id": request.approval_id,
                "tenant_id": request.tenant_id,
                "status": request.status.value if kind != "requested" else "pending",
                "action": request.action,
                "action_id": request.action_id,
                "summary": request.summary,
                "risk": getattr(request.risk, "name", str(request.risk)).lower(),
                "run_id": request.run_id,
                "requested_by": request.requested_by,
                "approvers": request.approvers,
                "required": request.required,
                "diff_hash": request.diff_hash,
                "requested_at": request.requested_at,
                "expires_at": request.expires_at,
                "decided_at": request.decided_at if kind != "requested" else None,
                "decisions": [vote.model_dump(mode="json") for vote in request.decisions]
                if kind != "requested"
                else [],
            }
            return _Event(
                _event_id("approval", approval_id, kind),
                f"approval.{kind}",
                request.tenant_id,
                at,
                to_jsonable(data),
            )

        return make

    # -- sending ------------------------------------------------------------------------------

    async def deliver(self) -> tuple[int, int, int]:
        """Send the deliveries that are due. Returns (delivered, retrying, failed)."""
        rounds = await asyncio.gather(
            *(self._send_due(target) for target in self.targets), return_exceptions=True
        )
        outcomes: list[Counter[str]] = []
        for outcome in rounds:
            if isinstance(outcome, BaseException):
                raise outcome
            outcomes.append(outcome)
        total = sum(outcomes, Counter[str]())
        return total["delivered"], total["retrying"], total["failed"]

    async def _send_due(self, target: Target, stop: asyncio.Event | None = None) -> Counter[str]:
        """Send a target what is due, one after another, until nothing is left or ``stop`` is set.

        A target that gives no answer at all is left alone until the next round, rather than
        waited for again with every delivery.
        """
        outcomes: Counter[str] = Counter()
        while True:
            rows = await self.db.fetch_all(
                """
                SELECT event_id FROM hg_webhook_deliveries
                WHERE webhook_id = :webhook_id AND status = 'pending' AND next_attempt_at <= :now
                  AND (claimed_until IS NULL OR claimed_until < :now)
                ORDER BY next_attempt_at, event_id LIMIT :limit
                """,
                {"webhook_id": target.id, "now": self.clock.now(), "limit": self.batch_size},
            )
            for row in rows:
                if stop is not None and stop.is_set():
                    return outcomes
                outcome, answered = await self._attempt(target, str(row["event_id"]))
                if outcome is not None:
                    outcomes[outcome] += 1
                if not answered:
                    return outcomes
            if len(rows) < self.batch_size:
                return outcomes

    async def _attempt(self, target: Target, event_id: str) -> tuple[str | None, bool]:
        """Claim a delivery and send it once.

        Returns what became of it (``None`` when another dispatcher has it), and whether the
        target answered.
        """
        now = self.clock.now()
        allowed = target.timeout + _CLAIM_SLACK
        until = now + allowed
        claimed = await self.db.fetch_one(
            """
            UPDATE hg_webhook_deliveries SET claimed_until = :until, attempts = attempts + 1
            WHERE webhook_id = :webhook_id AND event_id = :event_id AND status = 'pending'
              AND next_attempt_at <= :now AND (claimed_until IS NULL OR claimed_until < :now)
            RETURNING type, payload, attempts
            """,
            {"until": until, "now": now, "webhook_id": target.id, "event_id": event_id},
        )
        if claimed is None:
            return None, True
        attempt = int(claimed["attempts"])
        delivery = Delivery(
            event_id=event_id,
            type=str(claimed["type"]),
            body=from_json(claimed["payload"]),
            attempt=attempt,
            db=self.db,
            clock=self.clock,
            client=self._client,
        )
        status: int | None = None
        problem: str | None
        refused = False
        try:
            # Once the claim has run out another dispatcher may send it, so the attempt ends then.
            async with asyncio.timeout(allowed) as limit:
                status, problem = await target.deliver(delivery)
        except DeliveryRefused as exc:
            status, problem, refused = exc.status, str(exc) or "refused", True
        except Exception as exc:
            if limit.expired():
                problem = f"no answer within {allowed:g} seconds"
            else:
                log.exception("target %s failed to deliver %s", target.id, event_id)
                problem = f"{type(exc).__name__}: {exc}"[:300]
        done = self.clock.now()
        if problem is None:
            outcome, state, due = "delivered", "delivered", done
        elif refused or attempt >= self.max_attempts:
            outcome, state, due = "failed", "failed", done
            log.warning(
                "webhook %s gave up on %s after %d attempts: %s", target.id, event_id, attempt, problem
            )
        else:
            wait = self.retry_schedule[min(attempt, len(self.retry_schedule)) - 1]
            outcome, state, due = "retrying", "pending", done + wait
        # Only the attempt that holds the claim says how it went: when the delivery was asked
        # for again meanwhile, or another dispatcher took it over, that one goes on.
        await self.db.execute(
            """
            UPDATE hg_webhook_deliveries
            SET status = :status, next_attempt_at = :due, last_status = :code, last_error = :error,
                delivered_at = :delivered_at, claimed_until = NULL
            WHERE webhook_id = :webhook_id AND event_id = :event_id AND claimed_until = :until
            """,
            {
                "status": state,
                "due": due,
                "code": status,
                "error": problem[:500] if problem is not None else None,
                "delivered_at": done if problem is None else None,
                "webhook_id": target.id,
                "event_id": event_id,
                "until": until,
            },
        )
        return outcome, problem is None or refused or status is not None

    # -- looking at deliveries ------------------------------------------------------------------

    async def deliveries(
        self, *, status: str | None = None, tenant_id: str | None = None, limit: int = 100
    ) -> list[dict[str, Any]]:
        """Recorded deliveries, newest first: what was sent, what waits, what failed."""
        clauses = ["1 = 1"]
        params: dict[str, Any] = {"limit": int(limit)}
        if status is not None:
            clauses.append("status = :status")
            params["status"] = status
        if tenant_id is not None:
            clauses.append("tenant_id = :tenant_id")
            params["tenant_id"] = tenant_id
        columns = (
            "webhook_id, event_id, tenant_id, type, status, attempts, next_attempt_at, last_status, "
            "last_error, created_at, delivered_at"
        )
        where = " AND ".join(clauses)
        rows = await self.db.fetch_all(
            f"SELECT {columns} FROM hg_webhook_deliveries WHERE {where} ORDER BY created_at DESC LIMIT :limit",  # noqa: S608
            params,
        )
        return [dict(row) for row in rows]

    async def prune(self, older_than: float | dt.timedelta, *, dry_run: bool = False) -> DeliveryPruneReport:
        """Delete the deliveries sent or given up on that were made more than ``older_than`` ago.

        Deliveries still waiting are kept. So is the record of a Slack message whose request
        is still pending, so its message can still be updated when it is decided.
        """
        cutoff = self.clock.now() - seconds_of(older_than)
        deliveries = "status IN ('delivered', 'failed') AND created_at < :cutoff"
        messages = "posted_at < :cutoff"
        if await self._has_approvals():
            messages += (
                " AND approval_id NOT IN (SELECT approval_id FROM hg_approvals WHERE status = 'pending')"
            )
        params = {"cutoff": cutoff}
        if dry_run:
            sent = await self.db.fetch_val(
                f"SELECT COUNT(*) FROM hg_webhook_deliveries WHERE {deliveries}",  # noqa: S608
                params,
            )
            posted = await self.db.fetch_val(
                f"SELECT COUNT(*) FROM hg_slack_messages WHERE {messages}",  # noqa: S608
                params,
            )
        else:
            sent = await self.db.execute(f"DELETE FROM hg_webhook_deliveries WHERE {deliveries}", params)  # noqa: S608
            posted = await self.db.execute(f"DELETE FROM hg_slack_messages WHERE {messages}", params)  # noqa: S608
        return DeliveryPruneReport(
            cutoff=cutoff, dry_run=dry_run, deliveries=int(sent or 0), slack_messages=int(posted or 0)
        )

    async def redeliver(self, webhook_id: str, event_id: str) -> bool:
        """Send a delivery again, whether it was sent, failed or still waits."""
        return bool(
            await self.db.execute(
                """
                UPDATE hg_webhook_deliveries
                SET status = 'pending', attempts = 0, next_attempt_at = :now, claimed_until = NULL
                WHERE webhook_id = :webhook_id AND event_id = :event_id
                """,
                {"now": self.clock.now(), "webhook_id": webhook_id, "event_id": event_id},
            )
        )
