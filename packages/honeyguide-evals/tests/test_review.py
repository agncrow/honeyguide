"""Checks that wait for a person, and the queue they wait in."""

from __future__ import annotations

from typing import Any

import pytest

from honeyguide.core.clock import FakeClock
from honeyguide.core.db import Database, migrate
from honeyguide.core.errors import ConfigurationError, NotFoundError
from honeyguide.evals import (
    EVALS_MIGRATIONS,
    DbReviewQueue,
    EvalCase,
    InMemoryReviewQueue,
    ReviewQueue,
    Suite,
    apply_reviews,
    checks,
    human,
    labelled,
    make_scorer,
    promote,
    run_suite,
)
from honeyguide.evals.scoring import scorer_entry


@pytest.fixture(params=["memory", "database"])
async def queue(request: Any, db: Database, fake_clock: FakeClock) -> ReviewQueue:
    """Both queues, the one in the database on SQLite and on Postgres."""
    if request.param == "memory":
        return InMemoryReviewQueue(fake_clock)
    await migrate(db, EVALS_MIGRATIONS)
    return DbReviewQueue(db, fake_clock)


async def ask(queue: ReviewQueue, case_id: str = "double-charge", suite: str = "desk", **more: Any) -> Any:
    return await queue.add(
        tenant_id="acme",
        suite=suite,
        case_id=case_id,
        attempt=1,
        check="human",
        question="Is the tone right?",
        input={"text": "I was charged twice."},
        output={"reply": "Sorry about that."},
        **more,
    )


# -- the queue ----------------------------------------------------------------------------------


async def test_a_review_waits_until_somebody_decides(queue: ReviewQueue, fake_clock: FakeClock) -> None:
    review = await ask(queue)

    assert review.review_id.startswith("review_")
    assert (review.status, review.passed, review.value, review.reviewer) == ("pending", None, None, "")
    assert review.created_at == fake_clock.now()
    assert await queue.get(review.review_id) == review
    assert await queue.pending() == [review]
    assert await queue.decided() == []

    fake_clock.advance(60)
    decided = await queue.decide(review.review_id, passed=True, reviewer="dana", reason="Kind and short.")

    assert (decided.status, decided.passed, decided.value) == ("decided", True, 1.0)
    assert (decided.reviewer, decided.reason) == ("dana", "Kind and short.")
    assert decided.decided_at == review.created_at + 60
    assert decided.input == {"text": "I was charged twice."}
    assert decided.output == {"reply": "Sorry about that."}
    assert await queue.pending() == []
    assert await queue.decided() == [decided]
    assert await queue.get(review.review_id) == decided


async def test_a_decision_can_be_graded(queue: ReviewQueue) -> None:
    review = await ask(queue)

    decided = await queue.decide(review.review_id, passed=False, reviewer="dana", value=0.4)

    assert (decided.passed, decided.value) == (False, 0.4)
    other = await ask(queue, case_id="second")
    with pytest.raises(ConfigurationError, match="value must be between 0 and 1"):
        await queue.decide(other.review_id, passed=True, reviewer="dana", value=1.5)
    assert (await queue.get(other.review_id)).status == "pending"


async def test_a_review_is_decided_once(queue: ReviewQueue) -> None:
    review = await ask(queue)
    await queue.decide(review.review_id, passed=True, reviewer="dana")

    with pytest.raises(ConfigurationError, match=f"review {review.review_id} was already decided by dana"):
        await queue.decide(review.review_id, passed=False, reviewer="sam")

    assert (await queue.get(review.review_id)).passed is True


async def test_an_unknown_review_is_not_found(queue: ReviewQueue) -> None:
    with pytest.raises(NotFoundError, match="there is no review review_missing"):
        await queue.get("review_missing")
    with pytest.raises(NotFoundError):
        await queue.decide("review_missing", passed=True, reviewer="dana")


async def test_reviews_are_listed_oldest_first_by_suite_and_up_to_a_limit(
    queue: ReviewQueue, fake_clock: FakeClock
) -> None:
    first = await ask(queue, case_id="a")
    fake_clock.advance(1)
    second = await ask(queue, case_id="b", suite="billing")
    fake_clock.advance(1)
    third = await ask(queue, case_id="c")

    assert [r.case_id for r in await queue.pending()] == ["a", "b", "c"]
    assert [r.case_id for r in await queue.pending(suite="desk")] == ["a", "c"]
    assert [r.case_id for r in await queue.pending(limit=2)] == ["a", "b"]
    await queue.decide(third.review_id, passed=True, reviewer="dana")
    await queue.decide(first.review_id, passed=False, reviewer="dana")
    assert [r.case_id for r in await queue.decided()] == ["a", "c"]
    assert [r.case_id for r in await queue.decided(suite="billing")] == []
    assert [r.case_id for r in await queue.pending()] == [second.case_id]


async def test_any_json_can_be_kept_with_a_review(queue: ReviewQueue) -> None:
    review = await queue.add(
        tenant_id="acme",
        suite="s",
        case_id="c",
        attempt=3,
        check="tone",
        question="Is this fine? It's got 'quotes' and ünïcode.",
        input=None,
        output=["a", {"b": 1.5}, None],
    )

    loaded = await queue.get(review.review_id)

    assert (loaded.input, loaded.output, loaded.attempt, loaded.check) == (
        None,
        ["a", {"b": 1.5}, None],
        3,
        "tone",
    )
    assert loaded.question == "Is this fine? It's got 'quotes' and ünïcode."


async def test_the_fixture_of_the_plugin_gives_a_ready_queue(review_queue: DbReviewQueue) -> None:
    review = await ask(review_queue)

    assert await review_queue.pending() == [review]


# -- the check ----------------------------------------------------------------------------------


async def shout(question: dict[str, str]) -> str:
    return question["text"].upper()


def suite_with(*expect: Any, runs: int = 2) -> Suite:
    return Suite(
        "desk", cases=[EvalCase("one", {"text": "hello"}, expect=list(expect))], runs=runs, scope="acme"
    )  # type: ignore[arg-type]


async def test_a_human_check_leaves_the_attempt_pending() -> None:
    queue = InMemoryReviewQueue()
    suite = suite_with(checks.output(equals="HELLO"), human("Is it loud enough?"))

    result = await run_suite(suite, shout, review_queue=queue)

    case = result.case("one")
    assert [attempt.passed for attempt in case.attempts] == [None, None]
    assert (case.runs, case.pending, result.pending) == (0, 2, 2)
    score = case.attempts[0].scores[1]
    assert (score.name, score.pending, score.reason) == ("human", True, "waiting for a review")
    waiting = await queue.pending(suite="desk")
    assert [(r.case_id, r.attempt, r.question) for r in waiting] == [
        ("one", 1, "Is it loud enough?"),
        ("one", 2, "Is it loud enough?"),
    ]
    assert (waiting[0].tenant_id, waiting[0].input, waiting[0].output) == ("acme", {"text": "hello"}, "HELLO")
    assert score.review_id in {r.review_id for r in waiting}
    assert "2 waiting for review" in result.summary()
    assert "2 attempts wait for a review" in result.summary()


async def test_decisions_are_brought_into_the_result() -> None:
    queue = InMemoryReviewQueue()
    result = await run_suite(suite_with(human("Is it loud enough?"), runs=3), shout, review_queue=queue)
    first, second, _third = sorted(await queue.pending(), key=lambda review: review.attempt)

    await queue.decide(first.review_id, passed=True, reviewer="dana")
    await queue.decide(second.review_id, passed=False, reviewer="sam", reason="Too loud.")
    updated = await apply_reviews(result, queue)

    attempts = updated.case("one").attempts
    assert [attempt.passed for attempt in attempts] == [True, False, None]
    assert attempts[0].scores[0].reason == "decided by dana"
    assert attempts[0].scores[0].details == {"reviewer": "dana"}
    assert (attempts[1].scores[0].reason, attempts[1].scores[0].value) == ("Too loud.", 0.0)
    assert (updated.passes, updated.runs, updated.pending) == (1, 2, 1)
    # The result that was passed in is not changed.
    assert [attempt.passed for attempt in result.case("one").attempts] == [None, None, None]
    # A pending attempt is left out of a baseline.
    assert promote(updated).cases["one"].runs == 2


async def test_a_graded_review_counts_with_its_weight() -> None:
    queue = InMemoryReviewQueue()
    suite = Suite(
        "desk",
        cases=[
            EvalCase("one", {"text": "hi"}, expect=[checks.status(), human("How good?").configure(weight=3)])
        ],
        pass_mark=0.6,
    )
    result = await run_suite(suite, shout, review_queue=queue)
    (review,) = await queue.pending()

    await queue.decide(review.review_id, passed=True, reviewer="dana", value=0.5)
    updated = await apply_reviews(result, queue)

    attempt = updated.case("one").attempts[0]
    assert attempt.score == pytest.approx((1 * 1.0 + 3 * 0.5) / 4)
    assert attempt.passed is True


async def test_a_hard_human_check_fails_the_attempt_when_the_person_says_no() -> None:
    queue = InMemoryReviewQueue()
    suite = suite_with(human("Is anything in here confidential?").configure(hard=True), runs=1)
    result = await run_suite(suite, shout, review_queue=queue)
    (review,) = await queue.pending()

    await queue.decide(review.review_id, passed=False, reviewer="dana")
    updated = await apply_reviews(result, queue)

    attempt = updated.case("one").attempts[0]
    assert (attempt.passed, attempt.hard_failed) == (False, True)
    assert updated.hard_failures == 1


async def test_a_failed_hard_check_decides_without_waiting_for_the_person() -> None:
    queue = InMemoryReviewQueue()
    suite = suite_with(checks.no_leak("HELLO"), human("Is it loud enough?"), runs=1)

    result = await run_suite(suite, shout, review_queue=queue)

    attempt = result.case("one").attempts[0]
    assert (attempt.passed, attempt.hard_failed) == (False, True)
    assert result.pending == 0


async def test_only_a_sample_goes_to_a_person() -> None:
    queue = InMemoryReviewQueue()
    suite = suite_with(checks.status(), human("Is it loud enough?", sample=0.25), runs=40)

    result = await run_suite(suite, shout, review_queue=queue)
    again = await run_suite(suite, shout, review_queue=InMemoryReviewQueue())

    asked = len(await queue.pending())
    assert 3 <= asked <= 20
    assert result.pending == asked
    assert result.passes == 40 - asked
    skipped = next(a for a in result.case("one").attempts if a.passed)
    assert (skipped.scores[1].reason, skipped.scores[1].weight) == ("not sampled for review", 0.0)
    # The same attempts are sampled on every run of the suite.
    assert [a.passed for a in again.case("one").attempts] == [a.passed for a in result.case("one").attempts]


async def test_a_human_check_needs_a_queue_and_a_question() -> None:
    with pytest.raises(ConfigurationError, match="needs a person: pass review_queue="):
        await run_suite(suite_with(human("Is it loud enough?")), shout)
    with pytest.raises(ConfigurationError, match="needs a question"):
        human("  ")
    with pytest.raises(ConfigurationError, match="sample must be above 0 and at most 1"):
        human("Fine?", sample=0)


def test_a_human_check_can_be_written_in_a_suite_file() -> None:
    plain = make_scorer({"human": "Is the tone right?"})
    sampled = make_scorer({"human": {"question": "Is the tone right?", "sample": 0.2}, "weight": 2})

    assert scorer_entry(plain) == {"human": "Is the tone right?"}
    assert scorer_entry(sampled) == {
        "human": {"question": "Is the tone right?", "sample": 0.2},
        "weight": 2.0,
    }


async def test_decided_reviews_are_examples_for_calibrating_a_judge() -> None:
    queue = InMemoryReviewQueue()
    good, bad, open_one = await ask(queue, "a"), await ask(queue, "b"), await ask(queue, "c")
    await queue.decide(good.review_id, passed=True, reviewer="dana")
    await queue.decide(bad.review_id, passed=False, reviewer="dana")

    examples = labelled([*await queue.decided(), open_one])

    assert examples == [
        ({"text": "I was charged twice."}, {"reply": "Sorry about that."}, True),
        ({"text": "I was charged twice."}, {"reply": "Sorry about that."}, False),
    ]
