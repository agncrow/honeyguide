"""Which calls of a safe function are the same request, so that it is made once."""

from __future__ import annotations

import asyncio
import json
import threading
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from typing import Any

import pytest

from honeyguide.actions import PlaneSettings, SafeActions
from honeyguide.actions.safe import describe
from honeyguide.core import ActionResult, ActionStatus, Principal, RetryPolicy, Scope
from honeyguide.core.clock import FakeClock
from honeyguide.core.errors import PermanentError, TransientError

NewSafe = Callable[..., SafeActions]
Approve = Callable[[str | None], None]

DANA = Scope(tenant_id="default", principal=Principal(id="dana", roles=("approver",)))


def test_a_request_is_the_same_for_as_long_as_it_waits(new_safe: NewSafe) -> None:
    clock = FakeClock()
    made: list[str] = []
    safe = new_safe(clock=clock, repeat_window=600)

    @safe.tool
    def refund(order_id: str) -> str:
        """Refund an order."""
        made.append(order_id)
        return f"refund {len(made)}"

    waiting = refund(order_id="A-1")
    for _ in range(3):  # the agent asks again now and then, for more than half an hour
        clock.advance(660)
        assert refund(order_id="A-1").approval_id == waiting.approval_id
    assert len(safe.pending()) == 1

    safe.approve(waiting.approval_id or "", by="dana")
    clock.advance(599)
    assert refund(order_id="A-1").output == "refund 1"  # it ended less than ten minutes ago
    clock.advance(2)
    assert refund(order_id="A-1").status is ActionStatus.AWAITING_APPROVAL
    assert made == ["A-1"]


def test_a_request_of_a_conversation_is_no_answer_outside_of_it(new_safe: NewSafe) -> None:
    safe = new_safe()

    @safe.tool
    def refund(order_id: str) -> str:
        """Refund an order."""
        return "refunded"

    within = refund.invoke({"order_id": "A-1"}, thread="ticket-1")
    outside = refund(order_id="A-1")
    another = refund.invoke({"order_id": "A-1"}, thread="ticket-2")
    ada = Scope(tenant_id="default", principal=Principal(id="ada"))
    for_ada = refund.invoke({"order_id": "A-1"}, scope=ada)
    assert len({within.action_id, outside.action_id, another.action_id, for_ada.action_id}) == 4
    assert refund(order_id="A-1").action_id == outside.action_id
    assert refund.invoke({"order_id": "A-1"}, scope=ada).action_id == for_ada.action_id


def test_the_same_call_written_in_another_way_is_the_same_request(new_safe: NewSafe) -> None:
    received: list[Any] = []
    safe = new_safe()

    @safe.tool
    def refund(order_id: str, amount: float, currency: str = "USD", note: str | None = None) -> str:
        """Refund an order."""
        received.append((order_id, amount, currency, note))
        return "refunded"

    first = refund(order_id="A-1", amount=42)
    assert first.diff is not None
    # A person sees the whole call, with what was left out.
    assert first.diff.after_values() == {"order_id": "A-1", "amount": 42, "currency": "USD", "note": None}
    for arguments in (
        {"order_id": "A-1", "amount": 42.0},
        {"order_id": "A-1", "amount": "42"},
        {"order_id": "A-1", "amount": 42, "currency": "USD"},
        {"order_id": "A-1", "amount": 42, "note": None},
    ):
        assert refund.invoke(arguments).action_id == first.action_id
    assert refund(order_id="A-1", amount=42, currency="EUR").action_id != first.action_id
    safe.approve(first.approval_id or "", by="dana")
    assert received == [("A-1", 42.0, "USD", None)]
    assert isinstance(received[0][1], float)


# -- key= ------------------------------------------------------------------------------------------------------


def test_a_request_with_a_name_is_made_once_and_another_amount_does_not_pass_for_it(
    new_safe: NewSafe,
) -> None:
    made: list[int] = []
    safe = new_safe(trust="user")

    @safe.tool(risk="medium", key=lambda arguments: f"refund:{arguments['order_id']}")
    def refund(order_id: str, amount_cents: int, note: str = "") -> dict[str, Any]:
        """Refund an order, once."""
        made.append(amount_cents)
        return {"refund_id": "R-1", "amount_cents": amount_cents}

    first = refund(order_id="A-1", amount_cents=1000)
    assert first.reasons == []
    again = refund(order_id="A-1", amount_cents=1000)
    assert (again.status, again.output) == (ActionStatus.SUCCEEDED, first.output)

    other = refund(order_id="A-1", amount_cents=1500, note="more")
    assert other.action_id == first.action_id
    assert (other.ok, other.status, other.output) == (False, ActionStatus.INVALID, None)
    differs, answered = other.reasons
    assert differs == (
        "the same request was made before with other arguments (amount_cents was 1000, not 1500, "
        'note was "", not "more"), and it is made once'
    )
    assert json.loads(answered.removeprefix("that call answered: ")) == first.output
    assert describe(other) == f"Not done: {differs}. T{answered[1:]}"
    assert made == [1000]


def test_the_name_of_a_request_counts_for_everyone_in_the_tenant(new_safe: NewSafe) -> None:
    made: list[str] = []
    safe = new_safe(trust="user")

    @safe.tool(risk="medium", key=lambda arguments: f"refund:{arguments['order_id']}")
    def refund(order_id: str, amount_cents: int) -> str:
        """Refund an order."""
        made.append(order_id)
        return f"refund {len(made)}"

    def ask(amount_cents: int, user: str, tenant: str) -> ActionResult:
        scope = Scope(tenant_id=tenant, principal=Principal(id=user))
        return refund.invoke({"order_id": "A-1", "amount_cents": amount_cents}, scope=scope, thread=user)

    first = ask(1000, "ana", "acme")
    assert (first.status, first.output) == (ActionStatus.SUCCEEDED, "refund 1")
    again = ask(1000, "ben", "acme")
    assert (again.action_id, again.output) == (first.action_id, "refund 1")
    other = ask(1500, "ben", "acme")
    assert (other.action_id, other.status) == (first.action_id, ActionStatus.INVALID)
    elsewhere = ask(1500, "ben", "globex")
    assert (elsewhere.status, elsewhere.output) == (ActionStatus.SUCCEEDED, "refund 2")
    assert made == ["A-1", "A-1"]


def test_a_request_with_a_name_that_was_not_made_can_be_made_later(new_safe: NewSafe) -> None:
    clock = FakeClock()
    blocked = [True]
    safe = new_safe(clock=clock)

    @safe.tool(key=lambda arguments: f"refund:{arguments['order_id']}")
    def refund(order_id: str, amount_cents: int) -> str:
        """Refund an order, once."""
        if blocked:
            blocked.clear()
            raise PermanentError("the card is blocked")
        return "refunded"

    def approve(amount_cents: int) -> Any:
        waiting = refund(order_id="A-1", amount_cents=amount_cents)
        assert waiting.status is ActionStatus.AWAITING_APPROVAL
        return safe.approve(waiting.approval_id or "", by="dana")

    waiting = refund(order_id="A-1", amount_cents=1000)
    other = refund(order_id="A-1", amount_cents=1500)  # while the first one waits
    assert (other.status, other.approval_id) == (ActionStatus.INVALID, None)
    assert "About that call: Not done yet: this call waits" in describe(other)

    safe.reject(waiting.approval_id or "", by="dana", comment="too much")
    rejected = refund(order_id="A-1", amount_cents=1000)
    assert rejected.status is ActionStatus.REJECTED  # the "no" stands for these arguments ...
    approve(500)  # ... and not for others. The card was blocked.
    approve(500)
    assert refund(order_id="A-1", amount_cents=500).output == "refunded"
    assert "That call answered: refunded" in describe(refund(order_id="A-1", amount_cents=700))

    # A request that nobody decided on expires, and the next one is new.
    waiting = refund(order_id="B-1", amount_cents=1)
    clock.advance(90_000)
    assert refund(order_id="B-1", amount_cents=1).status is ActionStatus.EXPIRED
    assert refund(order_id="B-1", amount_cents=1).status is ActionStatus.AWAITING_APPROVAL


def test_the_name_of_a_request_is_not_asked_of_a_call_that_cannot_be_made(new_safe: NewSafe) -> None:
    safe = new_safe()

    @safe.tool(key=lambda arguments: f"refund:{arguments['order_id'].strip()}")
    def refund(order_id: str) -> str:
        """Refund an order."""
        return "refunded"

    missing = refund.invoke({})
    assert missing.status is ActionStatus.INVALID
    assert missing.reasons == ["invalid parameters: $: is missing the required field 'order_id'"]


def test_two_requests_with_one_name_at_the_same_time_are_one(new_safe: NewSafe) -> None:
    made: list[int] = []
    safe, other = new_safe(trust="user"), new_safe(trust="user")  # as in two processes

    def refund(order_id: str, amount_cents: int) -> str:
        """Refund an order, once."""
        made.append(amount_cents)
        time.sleep(0.2)
        return f"refunded {amount_cents}"

    def key(arguments: dict[str, Any]) -> str:
        return f"refund:{arguments['order_id']}"

    tools = [one.tool(refund, risk="medium", key=key) for one in (safe, other)]
    for one in tools:
        one.safe.start()
    ready = threading.Barrier(8)

    def call(number: int) -> Any:
        ready.wait()
        return tools[number % 2](order_id="A-1", amount_cents=number)

    with ThreadPoolExecutor(8) as pool:
        results = list(pool.map(call, range(8)))
    assert len(made) == 1
    assert len({result.action_id for result in results}) == 1
    for number, result in enumerate(results):
        assert (number == made[0]) == (not any("other arguments" in reason for reason in result.reasons))


# -- the outcome -----------------------------------------------------------------------------------------------------


def test_the_same_call_twice_at_the_same_time_is_made_once(new_safe: NewSafe) -> None:
    made: list[str] = []
    safe = new_safe(trust="user")

    @safe.tool(risk="medium")
    def refund(order_id: str) -> str:
        """Refund an order."""
        made.append(order_id)
        time.sleep(0.5)
        return "refunded"

    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(lambda _: refund(order_id="A-1"), range(2)))
    assert made == ["A-1"]
    first, second = sorted(results, key=lambda result: result.status is not ActionStatus.SUCCEEDED)
    assert describe(first) == "refunded"
    assert describe(second).startswith("Not finished yet: this call is being made right now (action act_")
    assert refund(order_id="A-1").output == "refunded"


def test_a_call_whose_outcome_is_being_found_out_is_not_called_undone(new_safe: NewSafe) -> None:
    down = [True]

    def find(key: str, arguments: dict[str, Any]) -> str:
        if down:
            raise ConnectionError("the payments API is down")
        return "refunded"

    safe = new_safe(trust="user")

    @safe.tool(risk="medium", lookup=find)
    def refund(order_id: str) -> str:
        """Refund an order."""
        raise TimeoutError("no answer")

    waiting = refund(order_id="A-1")
    assert waiting.status is ActionStatus.PENDING_RETRY
    assert waiting.reasons == [
        "it may have been made already: the outcome of the call could not be checked (UncertainOutcomeError)",
        "refund raised TimeoutError: no answer; it may or may not have been made",
    ]
    assert describe(waiting) == (
        "Not known yet: this call may or may not have been made, and that is being found out "
        f"(action {waiting.action_id}). Ask again with the same arguments to see how it ended."
    )
    down.clear()
    assert describe(refund(order_id="A-1")) == "refunded"


def test_a_call_that_could_not_be_made_says_so_once(new_safe: NewSafe) -> None:
    attempts: list[str] = []
    quick = RetryPolicy(max_attempts=2, initial_delay=0.01)
    safe = new_safe(
        trust="user", wait=20, poll_interval=0.02, settings=PlaneSettings(max_attempts=2, retry=quick)
    )

    @safe.tool(risk="medium")
    def refund(order_id: str) -> str:
        """Refund an order."""
        attempts.append(order_id)
        raise TransientError("the payments API is busy")

    failed = refund(order_id="A-1")
    assert describe(failed) == (
        f"Not done: the call failed 2 times, last with: the payments API is busy (action {failed.action_id})."
    )
    assert attempts == ["A-1", "A-1"]


@pytest.mark.parametrize("made", [True, False])
def test_what_a_person_found_out_is_the_answer(new_safe: NewSafe, made: bool) -> None:
    calls: list[str] = []
    safe = new_safe(trust="user")

    @safe.tool(risk="medium")
    def refund(order_id: str) -> str:
        """Refund an order."""
        calls.append(order_id)
        if len(calls) == 1:
            raise ConnectionResetError("connection reset")
        return "refunded"

    lost = refund.invoke({"order_id": "A-1"}, thread="ticket-1")
    assert "Unknown outcome" in describe(lost)
    safe.run(lambda plane: plane.resolve(lost.action_id, scope=DANA, applied=made, note="see R-7"))
    again = refund.invoke({"order_id": "A-1"}, thread="ticket-1")
    if made:
        assert again.status is ActionStatus.SUCCEEDED
        assert (
            describe(again) == f"Done: dana found that the call was made: see R-7 (action {lost.action_id})."
        )
        assert calls == ["A-1"]
    else:
        assert again.output == "refunded"
        assert calls == ["A-1", "A-1"]


def test_whoever_waits_for_a_decision_makes_the_call(new_safe: NewSafe, approve_elsewhere: Approve) -> None:
    threads: dict[str, int] = {}
    # It looks for a decision once a minute, and hears of one that is made in this process.
    safe = new_safe(wait=60, poll_interval=60, sweep_interval=0.05)

    @safe.tool
    def refund(order_id: str) -> str:
        """Refund an order."""
        threads[order_id] = threading.get_ident()
        return "refunded"

    def call() -> tuple[int, Any]:
        return threading.get_ident(), refund(order_id="A-1")

    with ThreadPoolExecutor(1) as pool:
        waiting = pool.submit(call)
        while not (requests := safe.pending()):
            time.sleep(0.02)
        safe.approve(requests[0].approval_id, by="dana")
        thread, result = waiting.result(10)
    assert result.output == "refunded"
    assert threads == {"A-1": thread}


def test_every_request_that_waits_is_listed(new_safe: NewSafe) -> None:
    safe = new_safe()

    @safe.tool
    def refund(order_id: str) -> str:
        """Refund an order."""
        return "refunded"

    async def ask() -> None:
        await asyncio.gather(*(refund.ainvoke({"order_id": f"A-{number}"}) for number in range(120)))

    asyncio.run(ask())
    assert len(safe.pending()) == 120


# -- shadow mode ---------------------------------------------------------------------------------------------------


def test_what_shadow_mode_recorded_is_no_answer_afterwards(new_safe: NewSafe) -> None:
    clock = FakeClock()
    made: list[str] = []

    def wrap(safe: SafeActions) -> Any:
        def refund(order_id: str) -> str:
            """Refund an order."""
            made.append(order_id)
            return "refunded"

        return safe.tool(refund, risk="medium")

    shadow, live = new_safe(mode="shadow", clock=clock, trust="user"), new_safe(clock=clock, trust="user")
    ask: list[Callable[[Any], Any]] = [
        lambda refund: refund(order_id="A-1"),
        lambda refund: refund.invoke({"order_id": "A-2"}, thread="ticket-1"),
    ]
    for call in ask:
        first = call(wrap(shadow))
        assert first.status is ActionStatus.SHADOWED
        assert call(wrap(shadow)).action_id == first.action_id
        assert call(wrap(live)).output == "refunded"
        assert call(wrap(live)).output == "refunded"
    assert made == ["A-1", "A-2"]


def test_shadow_mode_leaves_live_calls_alone(new_safe: NewSafe, approve_elsewhere: Approve) -> None:
    made: list[str] = []

    def wrap(safe: SafeActions) -> Any:
        def refund(order_id: str) -> str:
            """Refund an order."""
            made.append(order_id)
            return "refunded"

        return safe.tool(refund)

    live = new_safe()
    one, two = wrap(live)(order_id="A-1"), wrap(live)(order_id="A-2")
    live.close()

    shadow = new_safe(mode="shadow")
    refund = wrap(shadow)
    shadow.approve(one.approval_id or "", by="dana")
    approve_elsewhere(two.approval_id)
    shadow.tick()
    assert refund(order_id="A-1").status is ActionStatus.SHADOWED
    assert made == []

    back = new_safe()
    assert wrap(back)(order_id="A-1").output == "refunded"
    back.tick()
    assert made == ["A-1", "A-2"]
