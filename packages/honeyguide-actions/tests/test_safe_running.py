"""Where the functions behind SafeActions run, for how long, and what stops them."""

from __future__ import annotations

import asyncio
import contextvars
import logging
import os
import sqlite3
import subprocess
import sys
import textwrap
import threading
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from typing import Any

import pytest

from honeyguide.actions import PlaneSettings, SafeActions
from honeyguide.actions.running import LoopThread
from honeyguide.core import ActionStatus
from honeyguide.core.db import connect
from honeyguide.core.errors import ConfigurationError

NewSafe = Callable[..., SafeActions]
Approve = Callable[[str | None], None]

# A claim that ends long before the slow functions of these tests do.
SHORT_CLAIM = PlaneSettings(claim_seconds=0.6)

who: contextvars.ContextVar[str] = contextvars.ContextVar("who", default="nobody")


def eventually(check: Callable[[], Any], timeout: float = 10) -> Any:
    """Wait until ``check`` returns something true, and return that."""
    deadline = time.monotonic() + timeout
    while not (found := check()):
        assert time.monotonic() < deadline, "it did not happen in time"
        time.sleep(0.02)
    return found


# -- plain functions ----------------------------------------------------------------------------------------


def test_a_plain_function_runs_in_the_thread_that_calls_it(new_safe: NewSafe) -> None:
    shop = sqlite3.connect(":memory:")  # may be used in the thread that made it only
    shop.execute("CREATE TABLE refunds (order_id TEXT, by TEXT)")
    safe = new_safe(trust="user")

    @safe.tool(risk="medium")
    def refund(order_id: str) -> int:
        """Refund an order."""
        shop.execute("INSERT INTO refunds VALUES (?, ?)", (order_id, who.get()))
        return threading.get_ident()

    token = who.set("ada")
    try:
        assert refund(order_id="A-1").output == threading.get_ident()
    finally:
        who.reset(token)
    assert shop.execute("SELECT * FROM refunds").fetchall() == [("A-1", "ada")]


def test_a_call_made_by_the_approver_does_not_see_their_context(new_safe: NewSafe) -> None:
    seen: list[tuple[int, str]] = []
    safe = new_safe()

    @safe.tool
    def refund(order_id: str) -> str:
        """Refund an order."""
        seen.append((threading.get_ident(), who.get()))
        return "refunded"

    waiting = refund(order_id="A-1")
    token = who.set("dana")
    try:
        safe.approve(waiting.approval_id or "", by="dana")
    finally:
        who.reset(token)
    assert seen == [(threading.get_ident(), "nobody")]
    assert refund(order_id="A-1").output == "refunded"


@pytest.mark.parametrize("asynchronous", [False, True])
def test_a_slow_function_may_take_as_long_as_it_takes(new_safe: NewSafe, asynchronous: bool) -> None:
    calls: list[str] = []
    safe = new_safe(trust="user", settings=SHORT_CLAIM, sweep_interval=0.05)

    def deploy(app: str) -> str:
        """Deploy an app."""
        calls.append(app)
        time.sleep(1.5)
        return "deployed"

    async def adeploy(app: str) -> str:
        """Deploy an app."""
        calls.append(app)
        await asyncio.sleep(1.5)
        return "deployed"

    # The housekeeping runs all the while, and would take over a call whose claim had ended.
    if asynchronous:
        result = asyncio.run(safe.tool(adeploy, risk="medium")(app="web"))
    else:
        result = safe.tool(deploy, risk="medium")(app="web")
    assert result.status is ActionStatus.SUCCEEDED
    assert result.output == "deployed"
    assert result.attempts == 1
    assert calls == ["web"]


def test_a_slow_call_is_not_made_twice_because_its_lookup_cannot_see_it_yet(new_safe: NewSafe) -> None:
    made: dict[str, str] = {}
    safe = new_safe(trust="user", settings=SHORT_CLAIM, sweep_interval=0.05)

    @safe.tool(risk="medium", key_argument="key", lookup=lambda key, arguments: made.get(key))
    def refund(order_id: str, key: str) -> str:
        """Refund an order."""
        time.sleep(1.5)
        assert key not in made
        made[key] = f"R-{len(made) + 1}"
        return made[key]

    assert refund(order_id="A-1").output == "R-1"
    time.sleep(0.3)
    assert len(made) == 1


def test_many_slow_calls_run_side_by_side(new_safe: NewSafe) -> None:
    safe = new_safe(trust="user", settings=SHORT_CLAIM)

    @safe.tool(risk="low")
    def export(number: int) -> int:
        """Export a report."""
        time.sleep(0.8)
        return number

    started = time.monotonic()
    with ThreadPoolExecutor(40) as pool:
        results = list(pool.map(export, range(40)))
    assert [result.output for result in results] == list(range(40))
    assert time.monotonic() - started < 10


def test_a_safe_function_may_call_another(new_safe: NewSafe) -> None:
    safe = new_safe(trust="user")

    @safe.tool(risk="low")
    def note(order_id: str) -> str:
        """Leave a note on an order."""
        return f"noted {order_id}"

    @safe.tool(risk="low")
    def refund(order_id: str) -> str:
        """Refund an order and leave a note."""
        time.sleep(0.05)
        return f"refunded, {note(order_id=order_id).output}"

    @safe.tool(risk="low")
    async def settle(order_id: str) -> str:
        """Settle an order."""
        return f"settled, {refund(order_id=order_id).output}"  # holds up its own event loop

    with ThreadPoolExecutor(20) as pool:
        results = list(pool.map(refund, [f"A-{number}" for number in range(20)]))
    assert {result.output for result in results} == {f"refunded, noted A-{number}" for number in range(20)}
    assert asyncio.run(settle(order_id="B-1")).output == "settled, refunded, noted B-1"


def test_what_a_plain_function_returns_is_awaited_if_it_can_be(new_safe: NewSafe) -> None:
    safe = new_safe(trust="user")

    async def later(order_id: str) -> str:
        await asyncio.sleep(0)
        return f"refunded {order_id}"

    refund = safe.tool(lambda order_id: later(order_id), name="tools.refund", risk="low")
    assert refund(order_id="A-1").output == "refunded A-1"


# -- async functions --------------------------------------------------------------------------------------------


class Client:
    """Like a connection pool: it works on the event loop it was made on, and on no other."""

    def __init__(self) -> None:
        self.loop = asyncio.get_running_loop()
        self.refunds: list[str] = []

    async def refund(self, order_id: str) -> str:
        if asyncio.get_running_loop() is not self.loop:
            raise RuntimeError("attached to a different loop")
        await asyncio.sleep(0)
        self.refunds.append(order_id)
        return f"refunded {order_id}"


async def test_an_async_function_runs_on_the_loop_of_the_application(
    new_safe: NewSafe, approve_elsewhere: Approve
) -> None:
    client = Client()
    safe = new_safe(sweep_interval=0.05)

    @safe.tool
    async def refund(order_id: str) -> str:
        """Refund an order."""
        return await client.refund(order_id)

    async def outcome(order_id: str) -> Any:
        for _ in range(200):
            result = await refund(order_id=order_id)
            if result.terminal:
                return result
            await asyncio.sleep(0.05)
        raise AssertionError("the call was not made")

    # Approved here, in async code, ...
    waiting = await refund(order_id="A-1")
    await safe.aapprove(waiting.approval_id or "", by="dana")
    assert client.refunds == ["A-1"]
    # ... with the method that holds up the event loop, ...
    waiting = await refund(order_id="A-2")
    safe.approve(waiting.approval_id or "", by="dana")
    assert (await outcome("A-2")).output == "refunded A-2"
    # ... in another thread, ...
    waiting = await refund(order_id="A-3")
    await asyncio.to_thread(safe.approve, waiting.approval_id or "", by="dana")
    assert (await outcome("A-3")).output == "refunded A-3"
    # ... and in another process, after which the housekeeping makes the call.
    waiting = await refund(order_id="A-4")
    await asyncio.to_thread(approve_elsewhere, waiting.approval_id)
    assert (await outcome("A-4")).output == "refunded A-4"
    assert client.refunds == ["A-1", "A-2", "A-3", "A-4"]


async def test_the_other_decisions_have_a_method_for_async_code_too(new_safe: NewSafe) -> None:
    safe = new_safe()

    @safe.tool
    async def refund(order_id: str) -> str:
        """Refund an order."""
        return "refunded"

    waiting = await refund(order_id="A-1")
    assert [request.approval_id for request in await safe.apending()] == [waiting.approval_id]
    await safe.areject(waiting.approval_id or "", by="dana", comment="too much")
    assert (await refund(order_id="A-1")).status is ActionStatus.REJECTED
    assert await safe.apending() == []
    assert (await safe.atick())["actions_resumed"] == 0


def test_an_event_loop_that_stops_during_a_call_leaves_the_rest_alone(
    new_safe: NewSafe, approve_elsewhere: Approve
) -> None:
    started = threading.Event()
    safe = new_safe(sweep_interval=0.05)

    @safe.tool
    async def refund(order_id: str, seconds: float) -> str:
        """Refund an order."""
        started.set()
        await asyncio.sleep(seconds)
        return f"refunded {order_id}"

    loop = asyncio.new_event_loop()
    thread = threading.Thread(target=loop.run_forever)
    thread.start()
    try:
        ask = refund.ainvoke({"order_id": "A-1", "seconds": 60})
        waiting = asyncio.run_coroutine_threadsafe(ask, loop).result(10)
        approve_elsewhere(waiting.approval_id)
        assert started.wait(10)  # the housekeeping makes the call on the loop of the application
    finally:
        loop.call_soon_threadsafe(loop.stop)
        thread.join()

    # Another call, approved now, does not wait for the one that will never end.
    waiting = asyncio.run(refund(order_id="A-2", seconds=0))
    approve_elsewhere(waiting.approval_id)
    done = eventually(lambda: (r := asyncio.run(refund(order_id="A-2", seconds=0))).terminal and r)
    assert done.output == "refunded A-2"
    lost = eventually(
        lambda: (r := asyncio.run(refund(order_id="A-1", seconds=60))).terminal and r, timeout=20
    )
    assert lost.status is ActionStatus.NEEDS_HUMAN
    assert any("stopped before it answered" in reason for reason in lost.reasons)
    for task in asyncio.all_tasks(loop):
        task.cancel()
    loop.run_until_complete(asyncio.sleep(0))
    loop.close()


async def test_a_limit_that_was_asked_for_stops_an_async_function(new_safe: NewSafe) -> None:
    safe = new_safe(trust="user", settings=PlaneSettings(claim_seconds=0.4, write_timeout=0.3))

    @safe.tool(risk="medium")
    async def refund(order_id: str) -> str:
        """Refund an order."""
        await asyncio.sleep(30)
        return "refunded"

    @safe.tool(risk="medium")
    def deploy(app: str) -> str:
        """Deploy an app."""
        time.sleep(0.8)
        return "deployed"

    result = await refund(order_id="A-1")
    assert result.status is ActionStatus.NEEDS_HUMAN
    assert "refund got no answer within 0.3 seconds (write_timeout)" in result.reasons[1]
    # A plain function cannot be stopped. Its answer counts, whenever it comes.
    assert (await deploy.ainvoke({"app": "web"})).output == "deployed"


# -- errors, exits, closing --------------------------------------------------------------------------------------


def test_an_unexpected_error_is_logged_and_told_to_the_person_who_finds_out(
    new_safe: NewSafe, caplog: pytest.LogCaptureFixture
) -> None:
    safe = new_safe(trust="user")

    @safe.tool(risk="medium")
    def refund(order_id: str) -> str:
        """Refund an order."""
        return {"id": "R-1"}["refund_id"]  # the API answered in another way than expected

    with caplog.at_level(logging.ERROR, logger="honeyguide.actions.safe"):
        result = refund(order_id="A-1")
    assert result.status is ActionStatus.NEEDS_HUMAN
    assert result.reasons[1] == "refund raised KeyError: 'refund_id'; it may or may not have been made"
    (logged,) = [record for record in caplog.records if record.name == "honeyguide.actions.safe"]
    assert logged.exc_info is not None
    assert isinstance(logged.exc_info[1], KeyError)


@pytest.mark.parametrize("asynchronous", [False, True])
def test_a_function_that_ends_the_program_ends_it_and_not_the_ledger(
    new_safe: NewSafe, asynchronous: bool
) -> None:
    safe = new_safe(trust="user")

    @safe.tool(risk="medium")
    def leave(code: int) -> str:
        """Leave."""
        if code:
            sys.exit(code)
        return "stayed"

    @safe.tool(risk="medium")
    async def aleave(code: int) -> str:
        """Leave."""
        if code:
            sys.exit(code)
        return "stayed"

    def call(code: int) -> Any:
        return asyncio.run(aleave(code=code)) if asynchronous else leave(code=code)

    with pytest.raises(SystemExit) as caught:
        call(3)
    assert caught.value.code == 3
    assert call(0).output == "stayed"
    assert call(3).status is ActionStatus.NEEDS_HUMAN  # recorded before the program went on to end


def test_closing_lets_a_call_in_flight_end(new_safe: NewSafe, approve_elsewhere: Approve) -> None:
    started = threading.Event()
    safe = new_safe(sweep_interval=0.05)

    def wrap(safe: SafeActions) -> Any:
        @safe.tool
        def refund(order_id: str) -> str:
            """Refund an order."""
            started.set()
            time.sleep(0.5)
            return "refunded"

        return refund

    waiting = wrap(safe)(order_id="A-1")
    approve_elsewhere(waiting.approval_id)
    assert started.wait(10)
    safe.close()
    again = wrap(new_safe())(order_id="A-1")
    assert again.status is ActionStatus.SUCCEEDED
    assert again.attempts == 1


def test_closing_ends_the_wait_for_a_decision(new_safe: NewSafe) -> None:
    safe = new_safe(wait=60, poll_interval=30)

    @safe.tool
    def refund(order_id: str) -> str:
        """Refund an order."""
        return "refunded"

    with ThreadPoolExecutor(1) as pool:
        call = pool.submit(refund, order_id="A-1")
        eventually(safe.pending)
        safe.close()
        assert call.result(5).status is ActionStatus.AWAITING_APPROVAL


def test_a_slow_call_does_not_hold_up_the_others(new_safe: NewSafe, approve_elsewhere: Approve) -> None:
    release = threading.Event()
    done: list[str] = []
    safe = new_safe(sweep_interval=0.05)

    @safe.tool
    def refund(order_id: str) -> str:
        """Refund an order."""
        if order_id == "slow":
            assert release.wait(20)
        done.append(order_id)
        return "refunded"

    orders = ["slow", "A-1", "A-2", "A-3"]
    for request in [refund(order_id=order) for order in orders]:
        approve_elsewhere(request.approval_id)
    eventually(lambda: len(done) == 3)
    assert "slow" not in done
    release.set()
    eventually(lambda: sorted(done) == sorted(orders))


def test_calls_approved_while_the_application_was_down_are_made_when_it_starts(
    new_safe: NewSafe, approve_elsewhere: Approve
) -> None:
    done = threading.Event()

    def wrap(safe: SafeActions) -> Any:
        @safe.tool
        def refund(order_id: str) -> str:
            """Refund an order."""
            done.set()
            return "refunded"

        return refund

    before = new_safe()
    waiting = wrap(before)(order_id="A-1")
    before.close()
    approve_elsewhere(waiting.approval_id)
    after = new_safe(sweep_interval=0.05)
    wrap(after)
    assert after.start() is after
    assert done.wait(10)  # and nobody called


# -- other processes -----------------------------------------------------------------------------------------------


def run_script(script: str, *arguments: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-W", "ignore::DeprecationWarning", "-c", textwrap.dedent(script), *arguments],
        capture_output=True,
        text=True,
        timeout=60,
    )


def test_a_program_that_ends_lets_a_call_in_flight_end(ledger_url: str) -> None:
    script = """
        import asyncio, sys, time
        from honeyguide.actions import SafeActions
        safe = SafeActions(sys.argv[1], trust="user", migrate=True)
        @safe.tool(risk="medium")
        def refund(order_id: str) -> str:
            '''Refund an order.'''
            time.sleep(1)
            return "refunded"
        async def main():
            try:
                await asyncio.wait_for(refund.ainvoke({"order_id": "A-1"}), 0.3)
            except TimeoutError:
                print("gave up")
        asyncio.run(main())
    """
    ended = run_script(script, ledger_url)
    assert ended.returncode == 0, ended.stderr
    assert ended.stdout.split("\n")[0] == "gave up"

    async def states() -> list[Any]:
        async with connect(ledger_url) as db:
            return [row["state"] for row in await db.fetch_all("SELECT state FROM hg_actions", {})]

    assert asyncio.run(states()) == ["succeeded"]


@pytest.mark.skipif(not hasattr(os, "fork"), reason="needs os.fork")
def test_a_forked_process_starts_over(ledger_url: str) -> None:
    script = """
        import multiprocessing, sys
        from honeyguide.actions import SafeActions
        from honeyguide.core.db import connect
        safe = SafeActions(sys.argv[1], trust="user", sweep_interval=0.05, migrate=True)
        given = SafeActions(connect("sqlite://"), trust="user", name="given")
        def refund(order_id: str) -> str:
            '''Refund an order.'''
            return f"refunded {order_id}"
        by_url, by_object = safe.tool(refund, risk="medium"), given.tool(refund, risk="medium")
        print("parent", by_url(order_id="A-1").output, by_object(order_id="A-1").output)
        def child(answers):
            answers.put(by_url(order_id="A-2").output)
            answers.put(by_url(order_id="A-1").action_id)
            try:
                by_object(order_id="A-2")
            except Exception as exc:
                answers.put(f"{type(exc).__name__}: {exc}")
        context = multiprocessing.get_context("fork")
        answers = context.Queue()
        process = context.Process(target=child, args=(answers,))
        process.start()
        print("child", answers.get(timeout=20))
        print(answers.get(timeout=20) == by_url(order_id="A-1").action_id)
        print(answers.get(timeout=20))
        process.join(20)
        print("exit code", process.exitcode)
        print("parent", by_url(order_id="A-3").output)
    """
    ended = run_script(script, ledger_url)
    assert ended.returncode == 0, ended.stderr
    lines = ended.stdout.splitlines()
    assert lines[:3] == ["parent refunded A-1 refunded A-1", "child refunded A-2", "True"]
    assert lines[3].startswith(
        "ConfigurationError: SafeActions 'given' was in use when this process was forked"
    )
    assert lines[4:] == ["exit code 0", "parent refunded A-3"]


def test_the_loop_of_safe_actions_runs_until_it_is_closed() -> None:
    worker = LoopThread("ledger")
    worker.loop.call_soon_threadsafe(sys.exit, 3)  # a policy that wants the program to stop
    worker.loop.call_soon_threadsafe(worker.loop.stop)
    still = asyncio.run_coroutine_threadsafe(asyncio.sleep(0, "still here"), worker.loop)
    assert still.result(10) == "still here"
    worker.stop(10)
    assert not worker.thread.is_alive()
    assert worker.loop.is_closed()


def test_an_async_function_never_runs_on_the_loop_of_safe_actions(
    new_safe: NewSafe, approve_elsewhere: Approve
) -> None:
    safe = new_safe(sweep_interval=0.1)
    threads: list[threading.Thread] = []

    @safe.tool
    async def note(text: str) -> str:
        """Leave a note."""
        threads.append(threading.current_thread())
        return text

    async def ask(plane: Any) -> Any:
        return await note.ainvoke({"text": "a"}), threading.current_thread()

    waiting, ledger = safe.run(ask)
    approve_elsewhere(waiting.approval_id)  # so that the housekeeping makes the call
    eventually(lambda: threads)
    assert ledger not in threads


def test_waiting_on_the_loop_of_safe_actions_is_refused(new_safe: NewSafe) -> None:
    safe = new_safe(trust="user")

    @safe.tool(risk="low")
    def note(text: str) -> str:
        """Leave a note."""
        return text

    async def on_its_own_loop(plane: Any) -> Any:
        with pytest.raises(RuntimeError, match="use the async method"):
            note(text="a")
        return (await note.ainvoke({"text": "b"})).output

    assert safe.run(on_its_own_loop) == "b"
    safe.close()
    with pytest.raises(ConfigurationError, match="is closed"):
        note(text="c")
