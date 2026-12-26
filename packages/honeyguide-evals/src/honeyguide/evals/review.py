"""Checks that need a person.

Some qualities neither an assertion nor a model can judge well enough. A :func:`human`
check puts the attempt on a review queue and leaves its score pending. A person decides
later, and :func:`apply_reviews` brings the decisions into the result.

The queue is a table in your database (:class:`DbReviewQueue`), so reviews survive the
process that asked for them, or a list in memory for tests.
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from typing import TYPE_CHECKING, Any, Literal, Protocol, runtime_checkable

from pydantic import BaseModel, ConfigDict

from honeyguide.core.canonical import to_jsonable
from honeyguide.core.clock import Clock, SystemClock
from honeyguide.core.db import Database, Migration, MigrationSet
from honeyguide.core.errors import ConfigurationError, NotFoundError
from honeyguide.core.ids import new_id

from .outcome import Outcome
from .scoring import Score, Scorer, grade, register

if TYPE_CHECKING:
    from .case import EvalCase
    from .runner import SuiteResult
    from .targets import EvalEnv

__all__ = [
    "EVALS_MIGRATIONS",
    "DbReviewQueue",
    "InMemoryReviewQueue",
    "Review",
    "ReviewQueue",
    "apply_reviews",
    "human",
    "labelled",
]

EVALS_MIGRATIONS = MigrationSet(
    package="evals",
    migrations=(
        Migration(
            version=1,
            name="reviews",
            statements=(
                """
                CREATE TABLE IF NOT EXISTS hg_eval_reviews (
                    review_id TEXT PRIMARY KEY,
                    tenant_id TEXT NOT NULL,
                    suite TEXT NOT NULL,
                    case_id TEXT NOT NULL,
                    attempt INTEGER NOT NULL,
                    check_name TEXT NOT NULL,
                    question TEXT NOT NULL,
                    input TEXT NOT NULL,
                    output TEXT NOT NULL,
                    status TEXT NOT NULL,
                    passed INTEGER,
                    value DOUBLE PRECISION,
                    reason TEXT NOT NULL DEFAULT '',
                    reviewer TEXT NOT NULL DEFAULT '',
                    created_at DOUBLE PRECISION NOT NULL,
                    decided_at DOUBLE PRECISION
                )
                """,
                "CREATE INDEX IF NOT EXISTS hg_eval_reviews_open ON hg_eval_reviews (status, suite, created_at)",
            ),
        ),
        Migration(
            version=2,
            name="live_scores",
            statements=(
                """
                CREATE TABLE IF NOT EXISTS hg_eval_live_scores (
                    evaluator TEXT NOT NULL,
                    run_id TEXT NOT NULL,
                    tenant_id TEXT NOT NULL,
                    workflow TEXT NOT NULL,
                    workflow_version TEXT NOT NULL,
                    run_status TEXT NOT NULL,
                    passed INTEGER,
                    score DOUBLE PRECISION NOT NULL,
                    failed TEXT NOT NULL,
                    scores TEXT NOT NULL,
                    ended_at DOUBLE PRECISION NOT NULL,
                    scored_at DOUBLE PRECISION NOT NULL,
                    PRIMARY KEY (evaluator, run_id)
                )
                """,
                "CREATE INDEX IF NOT EXISTS hg_eval_live_scores_ended ON hg_eval_live_scores (evaluator, ended_at)",
                "CREATE INDEX IF NOT EXISTS hg_eval_live_scores_scored ON hg_eval_live_scores (evaluator, scored_at)",
            ),
        ),
    ),
)
"""Migrations for the review queue and for the scores of live evals. Apply them with
:func:`honeyguide.core.db.migrate`, or pass them to the runtime as
``Runtime(db, migrations=[EVALS_MIGRATIONS])``."""


class Review(BaseModel):
    """One question for a person about one attempt."""

    model_config = ConfigDict(extra="forbid")

    review_id: str
    """The id of the review."""
    tenant_id: str
    """The tenant the attempt was made for."""
    suite: str
    """The suite."""
    case_id: str
    """The case."""
    attempt: int
    """The number of the attempt."""
    check: str
    """The name of the check that asked."""
    question: str
    """What the person is asked to decide."""
    input: Any = None
    """The input of the case."""
    output: Any = None
    """The answer under review."""
    status: Literal["pending", "decided"] = "pending"
    """Whether somebody has decided."""
    passed: bool | None = None
    """The decision."""
    value: float | None = None
    """A graded decision between 0 and 1, when the reviewer gave one."""
    reason: str = ""
    """The reviewer's comment."""
    reviewer: str = ""
    """Who decided."""
    created_at: float = 0.0
    """When the review was asked for."""
    decided_at: float | None = None
    """When it was decided."""


@runtime_checkable
class ReviewQueue(Protocol):
    """Where reviews wait for a person."""

    async def add(
        self,
        *,
        tenant_id: str,
        suite: str,
        case_id: str,
        attempt: int,
        check: str,
        question: str,
        input: Any = None,
        output: Any = None,
    ) -> Review:
        """Ask for a review."""
        ...

    async def get(self, review_id: str) -> Review:
        """One review."""
        ...

    async def pending(self, *, suite: str | None = None, limit: int = 100) -> list[Review]:
        """The reviews nobody has decided, oldest first."""
        ...

    async def decided(self, *, suite: str | None = None, limit: int = 1000) -> list[Review]:
        """The reviews that were decided, oldest first."""
        ...

    async def decide(
        self, review_id: str, *, passed: bool, reviewer: str, reason: str = "", value: float | None = None
    ) -> Review:
        """Record a person's decision."""
        ...


def _checked_value(passed: bool, value: float | None) -> float:
    if value is None:
        return 1.0 if passed else 0.0
    if not 0 <= value <= 1:
        raise ConfigurationError("a review's value must be between 0 and 1")
    return float(value)


class InMemoryReviewQueue:
    """A review queue in memory. For tests and for a single process."""

    def __init__(self, clock: Clock | None = None) -> None:
        self._clock = clock or SystemClock()
        self._reviews: dict[str, Review] = {}

    async def add(
        self,
        *,
        tenant_id: str,
        suite: str,
        case_id: str,
        attempt: int,
        check: str,
        question: str,
        input: Any = None,
        output: Any = None,
    ) -> Review:
        review = Review(
            review_id=new_id("review"),
            tenant_id=tenant_id,
            suite=suite,
            case_id=case_id,
            attempt=attempt,
            check=check,
            question=question,
            input=to_jsonable(input),
            output=to_jsonable(output),
            created_at=self._clock.now(),
        )
        self._reviews[review.review_id] = review
        return review

    async def get(self, review_id: str) -> Review:
        try:
            return self._reviews[review_id]
        except KeyError:
            raise NotFoundError(f"there is no review {review_id}") from None

    def _listed(self, status: str, suite: str | None, limit: int) -> list[Review]:
        found = [
            review
            for review in self._reviews.values()
            if review.status == status and (suite is None or review.suite == suite)
        ]
        return sorted(found, key=lambda review: (review.created_at, review.review_id))[:limit]

    async def pending(self, *, suite: str | None = None, limit: int = 100) -> list[Review]:
        return self._listed("pending", suite, limit)

    async def decided(self, *, suite: str | None = None, limit: int = 1000) -> list[Review]:
        return self._listed("decided", suite, limit)

    async def decide(
        self, review_id: str, *, passed: bool, reviewer: str, reason: str = "", value: float | None = None
    ) -> Review:
        review = await self.get(review_id)
        if review.status == "decided":
            raise ConfigurationError(f"review {review_id} was already decided by {review.reviewer}")
        decided = review.model_copy(
            update={
                "status": "decided",
                "passed": passed,
                "value": _checked_value(passed, value),
                "reason": reason,
                "reviewer": reviewer,
                "decided_at": self._clock.now(),
            }
        )
        self._reviews[review_id] = decided
        return decided


_COLUMNS = (
    "review_id, tenant_id, suite, case_id, attempt, check_name, question, input, output, status, "
    "passed, value, reason, reviewer, created_at, decided_at"
)


class DbReviewQueue:
    """A review queue in the ``hg_eval_reviews`` table.

    Create the table first::

        from honeyguide.core.db import migrate
        from honeyguide.evals import EVALS_MIGRATIONS

        await migrate(db, EVALS_MIGRATIONS)
    """

    def __init__(self, db: Database, clock: Clock | None = None) -> None:
        self._db = db
        self._clock = clock or SystemClock()

    @staticmethod
    def _review(row: Any) -> Review:
        data = dict(row)
        return Review(
            review_id=data["review_id"],
            tenant_id=data["tenant_id"],
            suite=data["suite"],
            case_id=data["case_id"],
            attempt=int(data["attempt"]),
            check=data["check_name"],
            question=data["question"],
            input=json.loads(data["input"]),
            output=json.loads(data["output"]),
            status=data["status"],
            passed=None if data["passed"] is None else bool(data["passed"]),
            value=None if data["value"] is None else float(data["value"]),
            reason=data["reason"],
            reviewer=data["reviewer"],
            created_at=float(data["created_at"]),
            decided_at=None if data["decided_at"] is None else float(data["decided_at"]),
        )

    async def add(
        self,
        *,
        tenant_id: str,
        suite: str,
        case_id: str,
        attempt: int,
        check: str,
        question: str,
        input: Any = None,
        output: Any = None,
    ) -> Review:
        review = Review(
            review_id=new_id("review"),
            tenant_id=tenant_id,
            suite=suite,
            case_id=case_id,
            attempt=attempt,
            check=check,
            question=question,
            input=to_jsonable(input),
            output=to_jsonable(output),
            created_at=self._clock.now(),
        )
        await self._db.execute(
            """
            INSERT INTO hg_eval_reviews
                (review_id, tenant_id, suite, case_id, attempt, check_name, question, input, output,
                 status, created_at)
            VALUES (:review_id, :tenant_id, :suite, :case_id, :attempt, :check_name, :question, :input,
                    :output, 'pending', :created_at)
            """,
            {
                "review_id": review.review_id,
                "tenant_id": tenant_id,
                "suite": suite,
                "case_id": case_id,
                "attempt": attempt,
                "check_name": check,
                "question": question,
                "input": json.dumps(review.input, sort_keys=True),
                "output": json.dumps(review.output, sort_keys=True),
                "created_at": review.created_at,
            },
        )
        return review

    async def get(self, review_id: str) -> Review:
        row = await self._db.fetch_one(
            f"SELECT {_COLUMNS} FROM hg_eval_reviews WHERE review_id = :review_id",  # noqa: S608 - fixed text
            {"review_id": review_id},
        )
        if row is None:
            raise NotFoundError(f"there is no review {review_id}")
        return self._review(row)

    async def _listed(self, status: str, suite: str | None, limit: int) -> list[Review]:
        rows = await self._db.fetch_all(
            f"""
            SELECT {_COLUMNS} FROM hg_eval_reviews
            WHERE status = :status AND (:suite = '' OR suite = :suite)
            ORDER BY created_at, review_id
            LIMIT :limit
            """,  # noqa: S608 - fixed text
            {"status": status, "suite": suite or "", "limit": int(limit)},
        )
        return [self._review(row) for row in rows]

    async def pending(self, *, suite: str | None = None, limit: int = 100) -> list[Review]:
        return await self._listed("pending", suite, limit)

    async def decided(self, *, suite: str | None = None, limit: int = 1000) -> list[Review]:
        return await self._listed("decided", suite, limit)

    async def decide(
        self, review_id: str, *, passed: bool, reviewer: str, reason: str = "", value: float | None = None
    ) -> Review:
        changed = await self._db.execute(
            """
            UPDATE hg_eval_reviews
            SET status = 'decided', passed = :passed, value = :value, reason = :reason,
                reviewer = :reviewer, decided_at = :decided_at
            WHERE review_id = :review_id AND status = 'pending'
            """,
            {
                "review_id": review_id,
                "passed": 1 if passed else 0,
                "value": _checked_value(passed, value),
                "reason": reason,
                "reviewer": reviewer,
                "decided_at": self._clock.now(),
            },
        )
        review = await self.get(review_id)
        if not changed:
            raise ConfigurationError(f"review {review_id} was already decided by {review.reviewer}")
        return review


class _Human(Scorer):
    asks_a_person = True

    def __init__(self, question: str, sample: float) -> None:
        if not question.strip():
            raise ConfigurationError("a human check needs a question")
        if not 0 < sample <= 1:
            raise ConfigurationError("sample must be above 0 and at most 1")
        self._question = question
        self._sample = sample
        self.name = "human"
        arguments: Any = question if sample == 1 else {"question": question, "sample": sample}
        self.spec = {"human": arguments}

    async def score(self, case: EvalCase, outcome: Outcome, env: EvalEnv) -> Score:
        if env.review_queue is None:
            raise ConfigurationError(
                f"check {self.name} needs a person: pass review_queue= when you run the suite"
            )
        if self._sample < 1 and env.random().random() >= self._sample:
            score = self.result(True, "not sampled for review")
            return score.model_copy(update={"weight": 0.0, "hard": False})
        review = await env.review_queue.add(
            tenant_id=env.scope.tenant_id,
            suite=env.suite,
            case_id=case.id,
            attempt=env.attempt,
            check=self.name,
            question=self._question,
            input=case.input,
            output=outcome.output,
        )
        return Score(
            name=self.name,
            value=0.0,
            passed=False,
            reason="waiting for a review",
            weight=self.weight,
            hard=self.hard,
            pending=True,
            review_id=review.review_id,
        )


@register("human")
def human(question: str, *, sample: float = 1.0) -> Scorer:
    """Ask a person.

    ::

        human("Is the tone right for a customer who was charged twice?", sample=0.2)

    The attempt goes on the review queue with the question, the input and the answer, and
    stays pending until somebody decides. ``sample`` sends only that share of the attempts
    to a person. The ones that are not sampled are left out of the score.
    """
    return _Human(question, sample)


async def apply_reviews(result: SuiteResult, queue: ReviewQueue) -> SuiteResult:
    """Bring the decisions that were made since into a result.

    Every pending score whose review has been decided gets the reviewer's verdict, and
    the attempt is graded again. Reviews that are still open stay pending. Returns a new
    result.
    """
    updated = result.model_copy(deep=True)
    for case in updated.cases:
        for attempt in case.attempts:
            changed = False
            scores: list[Score] = []
            for score in attempt.scores:
                if score.pending and score.review_id is not None:
                    review = await queue.get(score.review_id)
                    if review.status == "decided" and review.passed is not None:
                        score = score.model_copy(
                            update={
                                "pending": False,
                                "passed": review.passed,
                                "value": _checked_value(review.passed, review.value),
                                "reason": review.reason or f"decided by {review.reviewer}",
                                "details": {**score.details, "reviewer": review.reviewer},
                            }
                        )
                        changed = True
                scores.append(score)
            if changed:
                verdict = grade(scores, updated.pass_mark)
                attempt.scores = scores
                attempt.passed = verdict.passed
                attempt.score = verdict.score
                attempt.hard_failed = verdict.hard_failed
    return updated


def labelled(reviews: Sequence[Review]) -> list[tuple[Any, Any, bool]]:
    """Decided reviews as ``(input, output, passed)`` triples, for calibrating a judge."""
    return [
        (review.input, review.output, review.passed)
        for review in reviews
        if review.status == "decided" and review.passed is not None
    ]
