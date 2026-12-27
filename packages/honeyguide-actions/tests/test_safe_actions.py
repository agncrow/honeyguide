"""SafeActions: plain functions behind the action plane, for code that is not a Honeyguide workflow."""

from __future__ import annotations

import asyncio
import os
import threading
import time
import uuid
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest

from honeyguide.actions import ActionPlane, ApprovalStore, PlaneSettings, SafeActions
from honeyguide.actions.safe import describe
from honeyguide.core import ActionStatus, Principal, Scope
from honeyguide.core.clock import FakeClock
from honeyguide.core.db import connect
from honeyguide.core.errors import ConfigurationError, ValidationFailedError
from honeyguide.core.testing import PG_DSN_ENV, SimulatedCrash, crash_at

# Short claims, so that a call a "crashed" process held is taken over within the test.
QUICK = PlaneSettings(claim_seconds=0.6, write_timeout=0.5)


def _backends() -> list[Any]:
    marks = [] if os.environ.get(PG_DSN_ENV) else [pytest.mark.skip(reason=f"{PG_DSN_ENV} is not set")]
    return [pytest.param("sqlite", id="sqlite"), pytest.param("postgres", id="postgres", marks=marks)]


@pytest.fixture(params=_backends())
def place(request: pytest.FixtureRequest, tmp_path: Path) -> Iterator[Callable[[], dict[str, Any]]]:
    """Where a SafeActions keeps its ledger: the same database each time it is asked."""
    if request.param == "sqlite":
        url = f"sqlite:///{tmp_path / 'ledger.db'}"
        yield lambda: {"database": url}
        return
    from honeyguide.core.db.postgres import PostgresDatabase

    dsn = os.environ[PG_DSN_ENV]
    schema = f"hgtest_{uuid.uuid4().hex[:12]}"
    yield lambda: {"database": PostgresDatabase(dsn, schema=schema, max_size=4), "migrate": True}

    async def drop() -> None:
        db = PostgresDatabase(dsn, max_size=1)
        await db.open()
        try:
            await db.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')
        finally:
            await db.close()

    asyncio.run(drop())


class Payments:
    """A payments API that remembers each refund with its idempotency key."""

    def __init__(self) -> None:
        self.refunds: list[dict[str, Any]] = []
        self.calls = 0

    def refund(self, order_id: str, amount_cents: int, key: str | None = None) -> dict[str, Any]:
        self.calls += 1
        for made in self.refunds:
            if key is not None and made["key"] == key:
                return made["answer"]  # type: ignore[no-any-return]
        answer = {
            "refund_id": f"R-{len(self.refunds) + 1}",
            "order_id": order_id,
            "amount_cents": amount_cents,
        }
        self.refunds.append({"key": key, "answer": answer})
        return answer

    def find(self, key: str) -> dict[str, Any] | None:
        for made in self.refunds:
            if made["key"] == key:
                return made["answer"]  # type: ignore[no-any-return]
        return None


def make_safe(place: Callable[[], dict[str, Any]], **options: Any) -> SafeActions:
    options.setdefault("sweep_interval", None)
    return SafeActions(**place(), **options)


def test_a_high_risk_call_waits_for_a_person_and_is_made_once(place: Callable[[], dict[str, Any]]) -> None:
    payments = Payments()
    with make_safe(place) as safe:

        @safe.tool
        def refund(order_id: str, amount_cents: int) -> dict[str, Any]:
            """Refund part of an order to the customer's card."""
            return payments.refund(order_id, amount_cents)

        first = refund(order_id="A-100", amount_cents=4250)
        assert first.status is ActionStatus.AWAITING_APPROVAL
        assert first.approval_id is not None
        assert first.output is None
        assert payments.calls == 0
        assert [request.approval_id for request in safe.pending()] == [first.approval_id]

        decided = safe.approve(first.approval_id, by="dana")
        assert decided.status.value == "approved"
        assert payments.calls == 1  # the approval made the call at once

        again = refund("A-100", 4250)
        assert again.status is ActionStatus.SUCCEEDED
        assert again.action_id == first.action_id
        assert again.output == {"refund_id": "R-1", "order_id": "A-100", "amount_cents": 4250}
        assert refund(order_id="A-100", amount_cents=4250).output == again.output
        assert payments.calls == 1
        assert safe.pending() == []
        assert refund.action == "tools.refund"
        assert refund.parameters["required"] == ["order_id", "amount_cents"]
        assert refund.__doc__ == "Refund part of an order to the customer's card."


def test_a_low_risk_call_steered_by_your_own_people_is_made_at_once(
    place: Callable[[], dict[str, Any]],
) -> None:
    with make_safe(place, trust="user") as safe:

        @safe.tool(risk="medium")
        def add_note(ticket: str, text: str) -> str:
            """Add a note to a ticket."""
            return f"noted on {ticket}: {text}"

        result = add_note(ticket="T-1", text="called the customer")
        assert result.status is ActionStatus.SUCCEEDED
        assert result.output == "noted on T-1: called the customer"


def test_text_from_outside_makes_a_medium_risk_call_wait(place: Callable[[], dict[str, Any]]) -> None:
    with make_safe(place) as safe:  # trust is external by default

        @safe.tool(risk="medium")
        def add_note(ticket: str, text: str) -> str:
            """Add a note to a ticket."""
            return "noted"

        result = add_note(ticket="T-1", text="hello")
        assert result.status is ActionStatus.AWAITING_APPROVAL
        assert "free text from outside the tenant influenced this change" in result.reasons


def test_policy_refusals_and_rejections_are_not_made(place: Callable[[], dict[str, Any]]) -> None:
    made: list[str] = []
    clock = FakeClock()
    with make_safe(place, clock=clock, repeat_window=600) as safe:

        @safe.tool(risk="critical")
        def wipe(table: str) -> None:
            """Delete every row of a table."""
            made.append(table)

        @safe.tool
        def refund(order_id: str) -> str:
            """Refund an order."""
            made.append(order_id)
            return "refunded"

        denied = wipe(table="customers")
        assert denied.status is ActionStatus.DENIED
        assert denied.reasons == ["critical actions are not automated"]
        assert describe(denied) == (
            f"Not done: the call was denied: critical actions are not automated (action {denied.action_id})."
        )
        # Policy refuses it again: asking again is a new action, refused like the first.
        assert wipe(table="customers").action_id != denied.action_id

        waiting = refund(order_id="A-1")
        assert waiting.approval_id is not None
        safe.reject(waiting.approval_id, by="dana", comment="already refunded by phone")
        # A person said no to this call: asking again answers so, and asks nobody again.
        rejected = refund(order_id="A-1")
        assert rejected.status is ActionStatus.REJECTED
        assert rejected.action_id == waiting.action_id
        assert describe(rejected).startswith("Not done: the call was rejected: rejected by dana")
        assert safe.pending() == []
        # After the window, the same call is a new request for a person.
        clock.advance(1_000)
        anew = refund(order_id="A-1")
        assert anew.status is ActionStatus.AWAITING_APPROVAL
        assert anew.action_id != waiting.action_id
        assert made == []


def test_the_same_request_is_one_action_for_a_while_or_for_a_whole_thread(
    place: Callable[[], dict[str, Any]],
) -> None:
    clock = FakeClock()
    with make_safe(place, trust="user", clock=clock, repeat_window=600) as safe:
        sent: list[str] = []

        @safe.tool(risk="low")
        def send_email(to: str, subject: str) -> str:
            """Send an email."""
            sent.append(to)
            return f"sent {len(sent)}"

        assert send_email(to="ada@example.com", subject="Your refund").output == "sent 1"
        clock.advance(300)
        assert send_email(to="ada@example.com", subject="Your refund").output == "sent 1"
        clock.advance(1_000)
        assert send_email(to="ada@example.com", subject="Your refund").output == "sent 2"

        in_thread = send_email.invoke({"to": "bob@example.com", "subject": "Hi"}, thread="ticket-7")
        clock.advance(86_400 * 3)
        again = send_email.invoke({"to": "bob@example.com", "subject": "Hi"}, thread="ticket-7")
        assert again.action_id == in_thread.action_id
        other = send_email.invoke({"to": "bob@example.com", "subject": "Hi"}, thread="ticket-8")
        assert other.action_id != in_thread.action_id
        assert sent == ["ada@example.com", "ada@example.com", "bob@example.com", "bob@example.com"]


def test_a_key_names_the_request(place: Callable[[], dict[str, Any]]) -> None:
    payments = Payments()
    with make_safe(place, trust="user") as safe:

        @safe.tool(risk="medium", key=lambda arguments: f"refund:{arguments['order_id']}")
        def refund(order_id: str, amount_cents: int) -> dict[str, Any]:
            """Refund an order, once."""
            return payments.refund(order_id, amount_cents)

        first = refund(order_id="A-100", amount_cents=4250)
        assert first.status is ActionStatus.SUCCEEDED
        other = refund(order_id="A-100", amount_cents=9999)  # the refund of A-100 was made, and not this one
        assert (other.action_id, other.status) == (first.action_id, ActionStatus.INVALID)
        assert "with other arguments (amount_cents was 4250, not 9999)" in other.reasons[0]
        assert refund(order_id="A-200", amount_cents=100).status is ActionStatus.SUCCEEDED
        assert payments.calls == 2


def test_shadow_mode_makes_no_call(place: Callable[[], dict[str, Any]]) -> None:
    made: list[str] = []
    with make_safe(place, mode="shadow") as safe:

        @safe.tool
        def refund(order_id: str) -> str:
            """Refund an order."""
            made.append(order_id)
            return "refunded"

        result = refund(order_id="A-1")
        assert result.status is ActionStatus.SHADOWED
        assert result.diff is not None
        assert result.diff.describe() == "call refund (order_id='A-1')"
        assert made == []


def test_the_key_argument_gets_the_idempotency_key_and_is_hidden(place: Callable[[], dict[str, Any]]) -> None:
    payments = Payments()
    with make_safe(place, trust="user") as safe:

        @safe.tool(risk="medium", key_argument="key")
        def refund(order_id: str, amount_cents: int, key: str) -> dict[str, Any]:
            """Refund an order."""
            return payments.refund(order_id, amount_cents, key)

        assert "key" not in refund.parameters["properties"]
        assert refund.parameters["required"] == ["order_id", "amount_cents"]
        result = refund(order_id="A-100", amount_cents=4250)
        assert result.status is ActionStatus.SUCCEEDED
        assert payments.refunds[0]["key"] == result.action_id
        with pytest.raises(ValidationFailedError, match="filled in by Honeyguide"):
            refund(order_id="A-100", amount_cents=4250, key="mine")


def test_a_call_that_failed_midway_is_sent_again_with_the_same_key(
    place: Callable[[], dict[str, Any]],
) -> None:
    payments = Payments()
    attempts: list[str] = []
    with make_safe(place, trust="user") as safe:

        @safe.tool(risk="medium", key_argument="key")
        def refund(order_id: str, key: str) -> dict[str, Any]:
            """Refund an order."""
            attempts.append(key)
            answer = payments.refund(order_id, 100, key)
            if len(attempts) == 1:
                raise ConnectionError("the answer was lost")
            return answer

        # The target makes a call with the same key once, so the plane sends it again at once.
        result = refund(order_id="A-100")
        assert result.status is ActionStatus.SUCCEEDED
        assert result.attempts == 2
        assert result.output == {"refund_id": "R-1", "order_id": "A-100", "amount_cents": 100}
        assert attempts == [result.action_id, result.action_id]
        assert len(payments.refunds) == 1


def test_a_lookup_settles_a_call_whose_answer_was_lost(place: Callable[[], dict[str, Any]]) -> None:
    payments = Payments()
    with make_safe(place, trust="user") as safe:

        @safe.tool(risk="medium", key_argument="key", lookup=lambda key, arguments: payments.find(key))
        def refund(order_id: str, key: str) -> dict[str, Any]:
            """Refund an order."""
            payments.refund(order_id, 100, key)
            raise TimeoutError("the payments API did not answer in time")

        result = _until(
            lambda: refund(order_id="A-100"), lambda r: r.status is not ActionStatus.PENDING_RETRY, safe
        )
        assert result.status is ActionStatus.SUCCEEDED
        assert result.output == {"refund_id": "R-1", "order_id": "A-100", "amount_cents": 100}
        assert payments.calls == 1


def test_without_a_key_or_a_lookup_an_unknown_outcome_goes_to_a_person(
    place: Callable[[], dict[str, Any]],
) -> None:
    calls: list[str] = []
    with make_safe(place, trust="user") as safe:

        @safe.tool(risk="medium")
        def refund(order_id: str) -> str:
            """Refund an order."""
            calls.append(order_id)
            raise ConnectionResetError("connection reset")

        result = refund(order_id="A-100")
        assert result.status is ActionStatus.NEEDS_HUMAN
        assert refund(order_id="A-100").status is ActionStatus.NEEDS_HUMAN
        assert calls == ["A-100"]  # never sent again on its own

        dana = Scope(tenant_id="default", principal=Principal(id="dana", roles=("approver",)))
        safe.run(lambda plane: plane.resolve(result.action_id, scope=dana, applied=False, note="no refund"))
        # Once a person found that it was not made, asking again is a new request.
        assert refund(order_id="A-100").action_id != result.action_id
        assert calls == ["A-100", "A-100"]


def test_a_crash_after_the_call_does_not_make_it_twice(place: Callable[[], dict[str, Any]]) -> None:
    payments = Payments()

    def wrap(safe: SafeActions) -> Any:
        @safe.tool(risk="medium", key_argument="key", lookup=lambda key, arguments: payments.find(key))
        def refund(order_id: str, amount_cents: int, key: str) -> dict[str, Any]:
            """Refund an order."""
            return payments.refund(order_id, amount_cents, key)

        return refund

    crashed = make_safe(place, trust="user", settings=QUICK)
    crash_at("actions.after_write")
    with pytest.raises(SimulatedCrash):
        wrap(crashed).invoke({"order_id": "A-100", "amount_cents": 4250}, thread="ticket-1")
    crashed.close()
    assert len(payments.refunds) == 1  # the refund was made; the ledger never heard back

    with make_safe(place, trust="user", settings=QUICK, wait=5) as safe:
        result = wrap(safe).invoke({"order_id": "A-100", "amount_cents": 4250}, thread="ticket-1")
    assert result.status is ActionStatus.SUCCEEDED
    assert result.output == {"refund_id": "R-1", "order_id": "A-100", "amount_cents": 4250}
    assert payments.calls == 1


async def test_an_async_function_runs_on_the_callers_loop(place: Callable[[], dict[str, Any]]) -> None:
    seen: list[asyncio.AbstractEventLoop] = []
    async with make_safe(place, trust="user") as safe:

        @safe.tool(risk="low")
        async def notify(channel: str) -> str:
            """Post a message."""
            seen.append(asyncio.get_running_loop())
            await asyncio.sleep(0)
            return f"posted to {channel}"

        result = await notify(channel="#support")
        assert result.status is ActionStatus.SUCCEEDED
        assert result.output == "posted to #support"
        assert seen == [asyncio.get_running_loop()]


async def test_a_plain_function_works_from_async_code_too(place: Callable[[], dict[str, Any]]) -> None:
    async with make_safe(place, trust="user") as safe:

        @safe.tool(risk="low")
        def add(a: int, b: int) -> int:
            """Add two numbers."""
            return a + b

        result = await add.ainvoke({"a": 2, "b": 3})
        assert result.output == 5
        assert add(a=1, b=1).output == 2  # works even while a loop runs here


def test_a_call_can_wait_for_the_decision(place: Callable[[], dict[str, Any]]) -> None:
    with make_safe(place, wait=10, poll_interval=0.05) as safe:

        @safe.tool
        def refund(order_id: str) -> str:
            """Refund an order."""
            return f"refunded {order_id}"

        def approve_soon() -> None:
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                pending = safe.pending()
                if pending:
                    safe.approve(pending[0].approval_id, by="dana")
                    return
                time.sleep(0.05)

        helper = threading.Thread(target=approve_soon)
        helper.start()
        result = refund(order_id="A-1")
        helper.join()
        assert result.status is ActionStatus.SUCCEEDED
        assert result.output == "refunded A-1"


def test_the_housekeeping_makes_a_call_approved_elsewhere(place: Callable[[], dict[str, Any]]) -> None:
    made = threading.Event()
    with make_safe(place, sweep_interval=0.05) as safe:

        @safe.tool
        def refund(order_id: str) -> str:
            """Refund an order."""
            made.set()
            return "refunded"

        waiting = refund(order_id="A-1")
        assert waiting.approval_id is not None
        # A person approves in another process, as `honeyguide approvals approve` does.
        approve_elsewhere(place, waiting.approval_id)
        assert made.wait(5)
        assert _until(lambda: refund(order_id="A-1"), lambda r: r.ok, safe).output == "refunded"


def approve_elsewhere(place: Callable[[], dict[str, Any]], approval_id: str) -> None:
    async def approve() -> None:
        given = place()
        database = given["database"]
        db = connect(database) if isinstance(database, str) else database
        await db.open()
        try:
            dana = Scope(tenant_id="default", principal=Principal(id="dana", roles=("approver",)))
            await ApprovalStore(db).approve(approval_id, scope=dana)
        finally:
            await db.close()

    asyncio.run(approve())


def _until(
    call: Callable[[], Any], done: Callable[[Any], bool], safe: SafeActions, timeout: float = 10
) -> Any:
    """Ask again, with the housekeeping in between, until ``done`` holds."""
    deadline = time.monotonic() + timeout
    result = call()
    while not done(result):
        if time.monotonic() > deadline:
            raise AssertionError(f"still {result.status.value}: {result.reasons}")
        time.sleep(0.1)
        safe.tick()
        result = call()
    return result


def test_wrapping_again_replaces_and_a_clash_is_refused(place: Callable[[], dict[str, Any]]) -> None:
    with make_safe(place, trust="user") as safe:

        def make(text: str) -> Callable[[], str]:
            def greet() -> str:
                """Greet."""
                return text

            return greet

        first = safe.tool(make("hi"))
        second = safe.tool(make("hi"), risk="low")  # the same function defined again
        assert second().output == "hi"
        assert first.action == second.action
        with pytest.raises(ConfigurationError, match="Give this one its own with name="):
            safe.tool(make("hello"), risk="low")

        def greet() -> str:
            """Another function with the same name."""
            return "hey"

        with pytest.raises(ConfigurationError, match="Give this one its own with name="):
            safe.tool(greet, risk="low")
        assert safe.tool(greet, risk="low", name="tools.greet_again")().output == "hey"


def test_configuration_mistakes_are_refused(tmp_path: Path) -> None:
    with pytest.raises(ConfigurationError):
        SafeActions(name="has space")
    with pytest.raises(ConfigurationError):
        SafeActions(wait=-1)
    with pytest.raises(ConfigurationError):
        SafeActions(sweep_interval=0)
    safe = SafeActions(f"sqlite:///{tmp_path / 'x.db'}", sweep_interval=None)

    def refund(order_id: str) -> str:
        """Refund."""
        return "ok"

    with pytest.raises(ConfigurationError, match="no argument 'key'"):
        safe.tool(refund, key_argument="key")
    with pytest.raises(ConfigurationError, match="LangChain tools"):
        safe.tool(refund, interrupt=True)
    with pytest.raises(ConfigurationError, match="wraps a function"):
        safe.tool(42)  # type: ignore[call-overload]
    wrapped = safe.tool(refund)
    safe.close()
    with pytest.raises(ConfigurationError, match="closed"):
        wrapped(order_id="A-1")
    safe.close()  # closing twice is fine


def test_the_plane_is_there_for_what_has_no_method(place: Callable[[], dict[str, Any]]) -> None:
    with make_safe(place, trust="user") as safe:

        @safe.tool(risk="low")
        def refund(order_id: str) -> str:
            """Refund an order."""
            return "refunded"

        async def engage(plane: ActionPlane) -> None:
            await plane.controls.engage("connector:tools.refund", reason="incident", by="user:oncall")

        safe.run(engage)
        blocked = refund(order_id="A-1")
        assert blocked.status is ActionStatus.BLOCKED
        assert "kill switch connector:tools.refund is engaged: incident" in blocked.reasons[0]
        assert safe.tick()["actions_resumed"] == 0
