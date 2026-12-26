"""Run a suite and keep what happened.

Every case is attempted several times, because one passing run proves little about a
system that does not always take the same path. The result of a case is therefore a
pass rate with a confidence interval, not a yes or a no.
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Callable, Coroutine, Iterable, Mapping, Sequence
from pathlib import Path
from typing import Any, Literal, TypeVar

from pydantic import BaseModel, ConfigDict, Field

from honeyguide.core.canonical import to_jsonable
from honeyguide.core.clock import Clock, SystemClock
from honeyguide.core.errors import ConfigurationError
from honeyguide.core.llm import ModelGateway
from honeyguide.core.stats import wilson_interval

from .case import EvalCase, Suite, file_names
from .checks import status as status_check
from .outcome import ModelUse, Outcome, Usage
from .review import ReviewQueue
from .scoring import Score, grade
from .targets import EvalEnv, Target, as_target

__all__ = ["AttemptResult", "CaseResult", "SuiteResult", "run_suite"]

log = logging.getLogger("honeyguide.evals")

T = TypeVar("T")

_MAX_OUTPUT_CHARS = 20_000


def count_attempts(count: int) -> str:
    """``1 attempt`` and ``3 attempts``, for sentences about a result."""
    return "1 attempt" if count == 1 else f"{count} attempts"


class AttemptResult(BaseModel):
    """One attempt at one case."""

    model_config = ConfigDict(extra="forbid")

    attempt: int
    """The number of the attempt, from 1."""
    passed: bool | None
    """Whether the attempt passed. ``None`` while a check waits for a person."""
    score: float
    """The weighted mean of the checks that are in."""
    hard_failed: bool = False
    """A hard check failed."""
    scores: list[Score] = Field(default_factory=list)
    """What every check said."""
    status: str = "completed"
    """How the attempt ended."""
    error: str | None = None
    """The error message, when the attempt failed or could not be run."""
    output: Any = None
    """The answer. A very long answer is cut."""
    usage: Usage = Field(default_factory=Usage)
    """Calls, tokens and cost."""
    latency_ms: float = 0.0
    """How long the attempt took."""
    model_use: dict[str, ModelUse] = Field(default_factory=dict)
    """The model calls by task type: which model served it, how often and at what cost."""
    trace_file: str | None = None
    """Where the trace of the attempt was saved, if it was."""

    @property
    def pending(self) -> bool:
        """A check waits for a person."""
        return self.passed is None

    @property
    def models(self) -> dict[str, str]:
        """Which model served each task type."""
        return {task_type: use.model for task_type, use in self.model_use.items()}

    def failed_checks(self) -> list[Score]:
        """The checks that were not satisfied."""
        return [score for score in self.scores if not score.pending and not score.passed]


class CaseResult(BaseModel):
    """Every attempt at one case, and the statistics over them."""

    model_config = ConfigDict(extra="forbid")

    case_id: str
    """The case's id."""
    description: str = ""
    """The case's description."""
    tags: list[str] = Field(default_factory=list)
    """The case's tags."""
    attempts: list[AttemptResult] = Field(default_factory=list)
    """The attempts, in order."""

    @property
    def decided(self) -> list[AttemptResult]:
        """The attempts that have a verdict."""
        return [attempt for attempt in self.attempts if attempt.passed is not None]

    @property
    def runs(self) -> int:
        """How many attempts have a verdict."""
        return len(self.decided)

    @property
    def passes(self) -> int:
        """How many attempts passed."""
        return sum(1 for attempt in self.attempts if attempt.passed)

    @property
    def pending(self) -> int:
        """How many attempts wait for a person."""
        return sum(1 for attempt in self.attempts if attempt.passed is None)

    @property
    def errors(self) -> int:
        """How many attempts could not be run at all."""
        return sum(1 for attempt in self.attempts if attempt.status == "error")

    @property
    def hard_failures(self) -> int:
        """In how many attempts a hard check failed."""
        return sum(1 for attempt in self.attempts if attempt.hard_failed)

    @property
    def pass_rate(self) -> float:
        """The share of decided attempts that passed."""
        return self.passes / self.runs if self.runs else 0.0

    @property
    def interval(self) -> tuple[float, float]:
        """The 95% Wilson interval of the pass rate."""
        return wilson_interval(self.passes, self.runs)

    @property
    def mean_score(self) -> float:
        """The average weighted score of the decided attempts."""
        decided = self.decided
        return sum(attempt.score for attempt in decided) / len(decided) if decided else 0.0

    @property
    def mean_cost_usd(self) -> float:
        """The average cost of an attempt."""
        return (
            sum(attempt.usage.cost_usd for attempt in self.attempts) / len(self.attempts)
            if self.attempts
            else 0.0
        )

    @property
    def mean_latency_ms(self) -> float:
        """The average time of an attempt."""
        return (
            sum(attempt.latency_ms for attempt in self.attempts) / len(self.attempts)
            if self.attempts
            else 0.0
        )

    def failures(self) -> dict[str, int]:
        """How many attempts each check failed in, most frequent first."""
        counts: dict[str, int] = {}
        for attempt in self.attempts:
            for score in attempt.failed_checks():
                counts[score.name] = counts.get(score.name, 0) + 1
        return dict(sorted(counts.items(), key=lambda item: (-item[1], item[0])))


class SuiteResult(BaseModel):
    """The result of one run of a suite."""

    model_config = ConfigDict(extra="forbid")

    schema_version: Literal["honeyguide.eval-result/v1"] = "honeyguide.eval-result/v1"
    suite: str
    """The suite's name."""
    target: str = ""
    """What was run."""
    runs_per_case: int = 1
    """How often each case was attempted, unless the case says otherwise."""
    pass_mark: float = 1.0
    """The weighted score an attempt needed to pass."""
    started_at: float = 0.0
    """When the run started, in seconds since the epoch."""
    finished_at: float = 0.0
    """When it ended."""
    cases: list[CaseResult] = Field(default_factory=list)
    """The result of every case."""
    metadata: dict[str, Any] = Field(default_factory=dict)
    """Whatever the caller wanted to keep with the result, such as a commit or a model."""

    # -- totals ---------------------------------------------------------------------------------

    @property
    def runs(self) -> int:
        """How many attempts have a verdict, over all cases."""
        return sum(case.runs for case in self.cases)

    @property
    def passes(self) -> int:
        """How many attempts passed, over all cases."""
        return sum(case.passes for case in self.cases)

    @property
    def pending(self) -> int:
        """How many attempts wait for a person."""
        return sum(case.pending for case in self.cases)

    @property
    def errors(self) -> int:
        """How many attempts could not be run."""
        return sum(case.errors for case in self.cases)

    @property
    def hard_failures(self) -> int:
        """In how many attempts a hard check failed."""
        return sum(case.hard_failures for case in self.cases)

    @property
    def pass_rate(self) -> float:
        """The share of all decided attempts that passed."""
        return self.passes / self.runs if self.runs else 0.0

    @property
    def interval(self) -> tuple[float, float]:
        """The 95% Wilson interval of the suite's pass rate."""
        return wilson_interval(self.passes, self.runs)

    @property
    def total_cost_usd(self) -> float:
        """What all attempts cost together, without the judges."""
        return sum(attempt.usage.cost_usd for case in self.cases for attempt in case.attempts)

    @property
    def judge_cost_usd(self) -> float:
        """What the LLM judges cost."""
        return sum(
            float(score.details.get("judge_cost_usd") or 0.0)
            for case in self.cases
            for attempt in case.attempts
            for score in attempt.scores
        )

    def case(self, case_id: str) -> CaseResult:
        """The result of one case."""
        for case in self.cases:
            if case.case_id == case_id:
                return case
        raise KeyError(case_id)

    # -- files and text -------------------------------------------------------------------------

    def to_json(self, *, indent: int | None = 2) -> str:
        """The result as JSON text."""
        return self.model_dump_json(indent=indent)

    @classmethod
    def from_json(cls, text: str | bytes) -> SuiteResult:
        """Read a result from JSON text."""
        return cls.model_validate_json(text)

    def save(self, path: str | Path) -> Path:
        """Write the result to a file."""
        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(self.to_json() + "\n", encoding="utf-8")
        return target

    @classmethod
    def load(cls, path: str | Path) -> SuiteResult:
        """Read a result from a file."""
        try:
            return cls.from_json(Path(path).read_text(encoding="utf-8"))
        except OSError as exc:
            raise ConfigurationError(f"cannot read {path}: {exc.strerror or exc}") from exc
        except ValueError as exc:
            raise ConfigurationError(f"{path} is not an eval result: {exc}") from exc

    def summary(self) -> str:
        """A table of the cases for a terminal."""
        width = max([len(case.case_id) for case in self.cases] + [4])
        lines = [f"{'case':<{width}}  passed  rate   95% interval   failed checks"]
        for case in self.cases:
            low, high = case.interval
            failed = ", ".join(f"{name} ({count})" for name, count in case.failures().items())
            pending = f"  {case.pending} waiting for review" if case.pending else ""
            lines.append(
                f"{case.case_id:<{width}}  {case.passes:>2}/{case.runs:<3}  {case.pass_rate:>4.0%}   "
                f"{low:.2f} to {high:.2f}   {failed}{pending}".rstrip()
            )
        low, high = self.interval
        lines.append(
            f"{'all':<{width}}  {self.passes:>2}/{self.runs:<3}  {self.pass_rate:>4.0%}   {low:.2f} to {high:.2f}"
        )
        notes = []
        if self.hard_failures:
            notes.append(f"{count_attempts(self.hard_failures)} failed a hard check")
        if self.errors:
            notes.append(f"{count_attempts(self.errors)} could not be run")
        if self.pending:
            notes.append(
                f"{count_attempts(self.pending)} {'waits' if self.pending == 1 else 'wait'} for a review"
            )
        if notes:
            lines.append("; ".join(notes))
        return "\n".join(lines)


def _kept_output(outcome: Outcome) -> Any:
    value = to_jsonable(outcome.output)
    text = json.dumps(value, ensure_ascii=False, default=str)
    if len(text) > _MAX_OUTPUT_CHARS:
        return text[:_MAX_OUTPUT_CHARS] + f"… (cut, {len(text)} characters)"
    return value


async def _gather(coroutines: Iterable[Coroutine[Any, Any, T]]) -> list[T]:
    """Run these together. When one raises, the others are stopped before the error goes on."""
    tasks = [asyncio.create_task(coroutine) for coroutine in coroutines]
    try:
        return await asyncio.gather(*tasks)
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


def _write(file: Path, text: str) -> None:
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_text(text, encoding="utf-8")


async def _attempt(
    suite: Suite,
    case: EvalCase,
    target: Target,
    number: int,
    *,
    clock: Clock | Callable[[], Clock] | None,
    judge: ModelGateway | None,
    review_queue: ReviewQueue | None,
    trace_file: Path | None,
    save_traces: str,
) -> AttemptResult:
    if clock is None:
        attempt_clock: Clock = SystemClock()
    elif isinstance(clock, type) or not isinstance(clock, Clock):
        # A class such as FakeClock has the methods of a clock too: it is a factory here.
        attempt_clock = clock()
    else:
        attempt_clock = clock
    env = EvalEnv(
        suite=suite.name,
        case_id=case.id,
        attempt=number,
        scope=case.scope_for(suite.scope),
        clock=attempt_clock,
        judge=judge,
        review_queue=review_queue,
    )
    try:
        try:
            outcome = await target.run(case, env)
        except ConfigurationError:
            raise
        except Exception as exc:
            outcome = Outcome(status="error", error=f"{type(exc).__name__}: {exc}")
        if outcome.status == "error":
            # Nothing ran, so there is nothing to check. Without this an attempt that could
            # not be run would pass every check that does not look at the answer, a judge
            # would be paid to read nothing, and a person would be asked to review it.
            scorers = [status_check("completed")]
        else:
            scorers = suite.checks_for(case) or [status_check("completed")]
        scores: list[Score] = []
        for scorer in scorers:
            try:
                score = await scorer.score(case, outcome, env)
            except ConfigurationError:
                raise
            except Exception as exc:
                score = Score(
                    name=scorer.name,
                    value=0.0,
                    passed=False,
                    reason=f"the check raised {type(exc).__name__}: {exc}",
                    weight=scorer.weight,
                    hard=scorer.hard,
                    details={"raised": True},
                )
            scores.append(score)
        verdict = grade(scores, suite.pass_mark)
    finally:
        try:
            await env.aclose()
        except Exception:
            # The attempt has its result, and the other attempts have databases of their own.
            log.warning("cleaning up after case %s, attempt %d, failed", case.id, number, exc_info=True)

    saved_trace: str | None = None
    wanted = save_traces == "all" or (save_traces == "failed" and verdict.passed is not True)
    if trace_file is not None and outcome.trace is not None and wanted:
        await asyncio.to_thread(_write, trace_file, outcome.trace.to_json(indent=2) + "\n")
        saved_trace = str(trace_file)
    return AttemptResult(
        attempt=number,
        passed=verdict.passed,
        score=verdict.score,
        hard_failed=verdict.hard_failed,
        scores=scores,
        status=outcome.status,
        error=outcome.error,
        output=_kept_output(outcome),
        usage=outcome.usage,
        latency_ms=outcome.latency_ms,
        model_use=dict(outcome.model_use),
        trace_file=saved_trace,
    )


async def run_suite(
    suite: Suite,
    target: Target | Callable[..., Any],
    *,
    runs: int | None = None,
    concurrency: int = 4,
    clock: Clock | Callable[[], Clock] | None = None,
    judge: ModelGateway | None = None,
    review_queue: ReviewQueue | None = None,
    traces_dir: str | Path | None = None,
    save_traces: Literal["failed", "all", "none"] = "failed",
    on_attempt: Callable[[EvalCase, AttemptResult], None] | None = None,
    metadata: Mapping[str, Any] | None = None,
    cases: Sequence[str] | None = None,
    tags: Sequence[str] | None = None,
) -> SuiteResult:
    """Run every case of a suite against a target and return the result.

    * ``target``: a :class:`Target`, or a plain function, which is wrapped in a
      :class:`CallableTarget`.
    * ``runs``: how often each case is attempted. Defaults to the suite's ``runs``. A
      case's own ``runs`` wins over both.
    * ``concurrency``: how many attempts run at the same time.
    * ``clock``: the clock attempts run on. A clock is shared by all attempts. A function,
      such as the class ``FakeClock``, is called once per attempt, so that every attempt
      has a clock of its own. The system clock by default.
    * ``judge``: the model gateway for judges that were given none of their own.
    * ``review_queue``: where checks that need a person put their questions.
    * ``traces_dir``: a folder for the traces of attempts. ``save_traces`` chooses which:
      the ``failed`` ones (the default), ``all`` or ``none``.
    * ``on_attempt``: called after every attempt, for progress output.
    * ``cases`` and ``tags``: run only the cases with these ids, or with one of these tags.
      An id that no case has is refused, and so are tags that no case has.

    A case without checks passes when the attempt completes.

    An attempt in which the target raises could not be run. It gets the status ``error``
    and fails. Its checks are not run: its one score, named ``status``, says what went
    wrong. A mistake in the set-up of the suite raises
    :class:`~honeyguide.core.errors.ConfigurationError` and ends the run: attempts that are
    under way are stopped.
    """
    if concurrency < 1:
        raise ConfigurationError("concurrency must be at least 1")
    if runs is not None and runs < 1:
        raise ConfigurationError("runs must be at least 1")
    chosen = suite.select(ids=cases, tags=tags) if cases is not None or tags is not None else suite
    if tags and suite.cases and not chosen.cases:
        among = "" if cases is None else f" among {', '.join(cases)}"
        label = "the tag" if len(tags) == 1 else "one of the tags"
        raise ConfigurationError(f"suite {suite.name} has no case with {label} {', '.join(tags)}{among}")
    resolved = as_target(target)
    folder = Path(traces_dir) if traces_dir is not None else None
    names = file_names(suite.cases)
    per_case = runs if runs is not None else suite.runs
    gate = asyncio.Semaphore(concurrency)
    timer = SystemClock()
    started = timer.now()

    async def attempt(case: EvalCase, number: int) -> AttemptResult:
        async with gate:
            result = await _attempt(
                chosen,
                case,
                resolved,
                number,
                clock=clock,
                judge=judge,
                review_queue=review_queue,
                trace_file=folder / f"{names[case.id]}.{number}.json" if folder is not None else None,
                save_traces=save_traces,
            )
        if on_attempt is not None:
            on_attempt(case, result)
        return result

    async def one_case(case: EvalCase) -> CaseResult:
        count = case.runs if case.runs is not None else per_case
        attempts = await _gather(attempt(case, number) for number in range(1, count + 1))
        return CaseResult(
            case_id=case.id, description=case.description, tags=list(case.tags), attempts=attempts
        )

    results = await _gather(one_case(case) for case in chosen.cases)
    return SuiteResult(
        suite=chosen.name,
        target=resolved.name,
        runs_per_case=per_case,
        pass_mark=chosen.pass_mark,
        started_at=started,
        finished_at=timer.now(),
        cases=results,
        metadata={**chosen.metadata, **dict(metadata or {})},
    )
