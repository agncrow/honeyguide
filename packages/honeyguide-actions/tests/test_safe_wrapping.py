"""What SafeActions wraps, what it refuses to wrap, and the arguments and answers of a call."""

from __future__ import annotations

import dataclasses
import datetime as dt
import decimal
import enum
import functools
import inspect
import logging
from collections.abc import AsyncIterator, Callable, Iterator
from pathlib import Path
from typing import Any

import pytest
from pydantic import BaseModel, Field, SecretStr, field_validator

from honeyguide.actions import SafeActions
from honeyguide.core import ActionStatus
from honeyguide.core.errors import ConfigurationError, ValidationFailedError

NewSafe = Callable[..., SafeActions]


@pytest.fixture
def safe(tmp_path: Path) -> Iterator[SafeActions]:
    with SafeActions(f"sqlite:///{tmp_path / 'ledger.db'}", trust="user", sweep_interval=None) as safe:
        yield safe


class Payments:
    """A client for one payments account."""

    def __init__(self, account: str) -> None:
        self.account = account

    def refund(self, order_id: str) -> str:
        """Refund an order."""
        return f"{order_id} refunded from {self.account}"


def refunder(account: str) -> Callable[[str], str]:
    def refund(order_id: str) -> str:
        """Refund an order."""
        return f"{order_id} refunded from {account}"

    return refund


def refund_from(account: str, order_id: str) -> str:
    """Refund an order."""
    return f"{order_id} refunded from {account}"


def with_default(account: str) -> Callable[..., str]:
    def refund(order_id: str, *, source: str = account) -> str:
        """Refund an order."""
        return f"{order_id} refunded from {source}"

    return refund


def one_of_two(eu: bool) -> Callable[[str], str]:
    if eu:

        def refund(order_id: str) -> str:
            """Refund an order in Europe."""
            return f"{order_id} refunded from eu"

    else:

        def refund(order_id: str) -> str:
            """Refund an order in America."""
            return f"{order_id} refunded from us"

    return refund


@pytest.mark.parametrize(
    "make",
    [
        refunder,
        lambda account: Payments(account).refund,
        lambda account: functools.partial(refund_from, account),
        with_default,
        lambda account: one_of_two(account == "eu"),
        lambda account: (lambda order_id: "eu") if account == "eu" else (lambda order_id: "us"),
    ],
    ids=["closure", "method", "partial", "default", "two definitions", "lambda"],
)
def test_two_functions_cannot_share_a_name(safe: SafeActions, make: Callable[[str], Any]) -> None:
    eu = safe.tool(make("eu"), name="tools.refund", risk="low")
    with pytest.raises(ConfigurationError, match="already has another tool named"):
        safe.tool(make("us"), name="tools.refund", risk="low")
    assert "eu" in eu.invoke({"order_id": "A-1"}).output
    # The same thing made anew, as when a notebook cell runs a second time, takes its own place.
    if "method" not in str(eu.fn):
        assert (
            "eu" in safe.tool(make("eu"), name="tools.refund", risk="low").invoke({"order_id": "A-2"}).output
        )
    us = safe.tool(make("us"), name="tools.refund_us", risk="low")
    assert "us" in us.invoke({"order_id": "A-1"}).output


def test_a_function_that_holds_the_same_is_the_same(safe: SafeActions) -> None:
    @dataclasses.dataclass
    class Settings:
        account: str
        client: Payments

    client = Payments("eu")

    def make(account: str, limits: Any, client: Payments = client) -> Callable[..., str]:
        settings = Settings(account, client)

        def helper(order_id: str) -> str:
            return f"{order_id} refunded from {settings.account}"

        def refund(order_id: str, depth: int = 0) -> str:
            """Refund an order."""
            if depth:
                return refund(order_id, depth - 1)  # so that it holds itself, too
            return helper(order_id) + str(limits)

        return refund

    first = safe.tool(make("eu", {"day": [1, 2]}), risk="low")
    again = safe.tool(make("eu", {"day": [1, 2]}), risk="low")
    assert again.action == first.action
    for other in (
        make("eu", {"day": [1, 3]}),
        make("us", {"day": [1, 2]}),
        make("eu", {"day": [1, 2]}, Payments("eu")),
    ):
        with pytest.raises(ConfigurationError, match="already has another tool"):
            safe.tool(other, risk="low")


def test_code_that_was_edited_replaces_the_old_code(safe: SafeActions) -> None:
    def cell(text: str) -> Any:
        names: dict[str, Any] = {"__name__": "__main__"}
        exec(text, names)
        return names["refund"]

    first = safe.tool(cell("def refund(order_id: str) -> str:\n    return 'v1'"), risk="low")
    assert first(order_id="A-1").output == "v1"
    second = safe.tool(cell("def refund(order_id: str) -> str:\n    return 'v2'"), risk="low")
    assert second(order_id="A-2").output == "v2"


def test_what_cannot_be_called_later_is_refused_when_it_is_wrapped(safe: SafeActions) -> None:
    def steps(order_id: str) -> Iterator[str]:
        yield order_id

    async def asteps(order_id: str) -> AsyncIterator[str]:
        yield order_id

    def by_position(order_id: str, /) -> str:
        return order_id

    def anything(*args: Any, **kwargs: Any) -> None: ...

    def refund(order_id: str) -> str:
        return order_id

    for target, problem in (
        (steps, "is a generator"),
        (asteps, "is a generator"),
        (by_position, "by position only"),
        (anything, r"\*args or \*\*kwargs only"),
        (Payments, "is a class"),
        (Payments.refund, "is a method, and in the class body it has no object yet"),
        (safe.tool(refund), "is a safe tool already"),
        (max, "the arguments of max cannot be told"),
    ):
        with pytest.raises(ConfigurationError, match=problem):
            safe.tool(target)

    with pytest.raises(ConfigurationError, match="is a method"):

        class Shop:
            @safe.tool
            def refund(self, order_id: str) -> str:
                return order_id


def test_a_wrapped_async_function_is_one(safe: SafeActions) -> None:
    @safe.tool(risk="low")
    async def refund(order_id: str) -> str:
        return order_id

    @safe.tool(risk="low")
    def cancel(order_id: str) -> str:
        return order_id

    if hasattr(inspect, "markcoroutinefunction"):
        assert inspect.iscoroutinefunction(refund)
    assert not inspect.iscoroutinefunction(cancel)


# -- arguments ---------------------------------------------------------------------------------------------------


class RefundRequest(BaseModel):
    order_id: str
    amount_cents: int = Field(gt=0, alias="amountCents")
    reference: str = "none"

    @field_validator("order_id")
    @classmethod
    def known(cls, value: str) -> str:
        if not value.startswith("A-"):
            raise ValueError("orders begin with A-")
        return value


def test_a_function_may_take_one_pydantic_model(new_safe: NewSafe) -> None:
    safe = new_safe(trust="user")

    @safe.tool(risk="low", key_argument="reference")
    def refund(request: RefundRequest) -> str:
        """Refund an order."""
        assert isinstance(request, RefundRequest)
        return f"{request.order_id} {request.amount_cents} {request.reference}"

    assert set(refund.parameters["properties"]) == {"order_id", "amountCents"}
    first = refund(RefundRequest(order_id="A-1", amountCents=5))
    assert first.output == f"A-1 5 {first.action_id}"
    fields = {"order_id": "A-1", "amountCents": 5}
    for again in (refund(fields), refund(request=fields), refund(**fields), refund.invoke(fields)):
        assert again.action_id == first.action_id
    with pytest.raises(ValidationFailedError, match="filled in by Honeyguide"):
        refund(RefundRequest(order_id="A-1", amountCents=5, reference="mine"))
    with pytest.raises(ValidationFailedError, match="takes a RefundRequest"):
        refund("A-1")


def test_the_functions_own_checks_run_before_a_person_is_asked(new_safe: NewSafe) -> None:
    safe = new_safe()

    @safe.tool
    def refund(request: RefundRequest) -> str:
        """Refund an order."""
        return "refunded"

    refused = refund(order_id="B-1", amountCents=5)
    assert refused.status is ActionStatus.INVALID
    assert refused.reasons == ["invalid parameters: order_id: orders begin with A-"]
    refused = refund(order_id="B-1", amountCents=0)
    assert refused.reasons == ["invalid parameters: amountCents: must be greater than 0"]
    assert safe.pending() == []


class Color(enum.Enum):
    RED = "red"


def test_arguments_arrive_as_they_were_given(new_safe: NewSafe) -> None:
    received: list[Any] = []
    safe = new_safe()

    @safe.tool
    def book(day: dt.date, price: decimal.Decimal, color: Color, blob: bytes, tags: set[str]) -> str:
        """Book a car."""
        received.append((day, price, color, blob, tags))
        return "booked"

    given = (dt.date(2026, 1, 2), decimal.Decimal("1.10"), Color.RED, b"\x00\xff", {"a", "b"})
    waiting = book(*given)
    safe.approve(waiting.approval_id or "", by="dana")
    assert received == [given]


def test_arguments_that_the_ledger_cannot_hold_are_refused(safe: SafeActions) -> None:
    @safe.tool(risk="low")
    def login(client: Any = None, password: SecretStr | None = None) -> str:
        """Log in."""
        return "in"

    with pytest.raises(ValidationFailedError, match="value of type object is not JSON serializable"):
        login(client=object())
    with pytest.raises(ValidationFailedError, match="SecretStr"):
        login(password=SecretStr("hunter2"))


# -- answers --------------------------------------------------------------------------------------------------------


class Odd:
    def __repr__(self) -> str:
        raise RuntimeError("no text")


def test_any_answer_is_recorded(new_safe: NewSafe, caplog: pytest.LogCaptureFixture) -> None:
    safe = new_safe(trust="user")
    client = object()
    endless: list[Any] = [1]
    endless.append(endless)
    deep: list[Any] = []
    for _ in range(5_000):
        deep = [deep]
    answers: dict[str, tuple[Any, Any]] = {
        "nothing": (None, None),
        "nan": ({"score": float("nan")}, {"score": "nan"}),
        "client": ({"by": client, "ok": True}, {"by": str(client), "ok": True}),
        "odd": ([1, Odd()], [1, "<Odd>"]),
        "endless": (endless, [1, "[1, [...]]"]),
        "keys": ({1: "a", (1, 2): "b"}, {"1": "a", "(1, 2)": "b"}),
        "bytes": (b"\xff", {"$bytes": "/w=="}),
        "text": ("a\ud800\x00", "a\ufffd\ufffd"),
        "money": (decimal.Decimal("1.10"), "1.10"),
    }

    @safe.tool(risk="low")
    def answer(which: str) -> Any:
        """Answer."""
        return deep if which == "deep" else answers[which][0]

    with caplog.at_level(logging.WARNING):
        for which, (_, expected) in answers.items():
            result = answer(which)
            assert result.status is ActionStatus.SUCCEEDED, which
            assert result.output == expected
            assert answer(which).output == expected  # the same from the ledger
        assert answer("deep").status is ActionStatus.SUCCEEDED
    assert caplog.records == []
