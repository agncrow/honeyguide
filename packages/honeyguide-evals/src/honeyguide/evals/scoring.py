"""Scores, scorers and the rubric that turns scores into a verdict.

A scorer looks at the :class:`~honeyguide.evals.Outcome` of one attempt and returns a
:class:`Score` between 0 and 1. A case has a list of scorers, each with a weight. The
rubric is short:

* a failed **hard** check fails the attempt, whatever the other scores are;
* otherwise the attempt's score is the weighted mean of its scores, and it passes at or
  above the pass mark;
* a score that waits for a person leaves the attempt **pending**.
"""

from __future__ import annotations

import inspect
from abc import ABC, abstractmethod
from collections.abc import Awaitable, Callable, Mapping, Sequence
from typing import TYPE_CHECKING, Any, overload

from pydantic import BaseModel, ConfigDict, Field

from honeyguide.core.errors import ConfigurationError

from .outcome import Outcome

if TYPE_CHECKING:
    from .case import EvalCase
    from .targets import EvalEnv

__all__ = [
    "CheckFunction",
    "FunctionScorer",
    "Score",
    "Scorer",
    "Verdict",
    "check",
    "grade",
    "make_scorer",
    "register",
    "registered",
    "scorer_entry",
]


class Score(BaseModel):
    """What one scorer said about one attempt."""

    model_config = ConfigDict(extra="forbid")

    name: str
    """The scorer's name."""
    value: float = Field(ge=0, le=1)
    """Between 0 and 1. A yes-or-no check gives 1 or 0."""
    passed: bool
    """Whether the scorer itself is satisfied."""
    reason: str = ""
    """Why, in a sentence. Shown in reports next to a failure."""
    weight: float = Field(default=1.0, ge=0)
    """How much the score counts in the attempt's weighted mean."""
    hard: bool = False
    """A failed hard check fails the attempt and is not weighed against anything."""
    pending: bool = False
    """The score waits for a person. ``value`` and ``passed`` mean nothing until then."""
    review_id: str | None = None
    """The entry in the review queue, for a pending score."""
    details: dict[str, Any] = Field(default_factory=dict)
    """Anything else the scorer wants to keep, such as a judge's raw answer."""


class Verdict(BaseModel):
    """The rubric's decision about one attempt."""

    model_config = ConfigDict(extra="forbid")

    passed: bool | None
    """``None`` while a score waits for a person."""
    score: float
    """The weighted mean of the scores that are in."""
    hard_failed: bool = False
    """A hard check failed."""
    failed: list[str] = Field(default_factory=list)
    """The names of the scorers that were not satisfied."""
    pending: list[str] = Field(default_factory=list)
    """The names of the scorers that wait for a person."""


def grade(scores: Sequence[Score], pass_mark: float = 1.0) -> Verdict:
    """Apply the rubric to the scores of one attempt.

    With the default pass mark of 1.0 every check has to reach full marks. Lower it when
    graded scores, such as a judge's, should be able to make up for each other.
    """
    decided = [score for score in scores if not score.pending]
    pending = [score.name for score in scores if score.pending]
    failed = [score.name for score in decided if not score.passed]
    hard_failed = any(score.hard and not score.passed for score in decided)
    weighed = [score for score in decided if not score.hard]
    total = sum(score.weight for score in weighed)
    mean = sum(score.weight * score.value for score in weighed) / total if total > 0 else 1.0
    if hard_failed:
        return Verdict(passed=False, score=mean, hard_failed=True, failed=failed, pending=pending)
    if pending:
        # A weighted mean that is already too low cannot be rescued by a hard check, but a
        # weighed review still can: wait for it.
        return Verdict(passed=None, score=mean, failed=failed, pending=pending)
    return Verdict(passed=mean >= pass_mark - 1e-9, score=mean, failed=failed)


class Scorer(ABC):
    """Base class of everything that scores an attempt.

    Subclass it and implement :meth:`score`, or wrap a function with :func:`check`.
    """

    name: str = "check"
    """Shown in reports. Give two scorers of the same kind different names."""
    weight: float = 1.0
    """How much the score counts in the attempt's weighted mean."""
    hard: bool = False
    """A failed hard check fails the attempt whatever the rest of the rubric says."""
    spec: dict[str, Any] | None = None
    """How this scorer is written in a suite file, when it can be."""
    label: str | None = None
    """A name given to this one check, kept when the check is written to a suite file."""
    asks_a_person: bool = False
    """The check puts questions on the review queue, so a suite with it needs one."""

    @abstractmethod
    async def score(self, case: EvalCase, outcome: Outcome, env: EvalEnv) -> Score:
        """Score one attempt."""

    # -- helpers for subclasses ---------------------------------------------------------------

    def result(self, passed: bool, reason: str = "", *, value: float | None = None, **details: Any) -> Score:
        """Build this scorer's :class:`Score`."""
        return Score(
            name=self.name,
            value=(1.0 if passed else 0.0) if value is None else min(1.0, max(0.0, value)),
            passed=passed,
            reason=reason,
            weight=self.weight,
            hard=self.hard,
            details=details,
        )

    def configure(
        self, *, name: str | None = None, weight: float | None = None, hard: bool | None = None
    ) -> Scorer:
        """Set the name, the weight or the hard flag. Returns the scorer itself."""
        if name is not None:
            self.name = name
            self.label = name
        if weight is not None:
            if weight < 0:
                raise ConfigurationError(f"the weight of {self.name} must not be negative")
            self.weight = weight
        if hard is not None:
            self.hard = hard
        return self

    def __repr__(self) -> str:
        flags = ", hard" if self.hard else ""
        return f"<{type(self).__name__} {self.name} weight={self.weight:g}{flags}>"


CheckFunction = Callable[["EvalCase", Outcome], "bool | float | str | Score | Awaitable[Any] | None"]
"""A function that checks one attempt. See :func:`check`."""


class FunctionScorer(Scorer):
    """A scorer made from a function. Build one with :func:`check`."""

    def __init__(
        self,
        function: CheckFunction,
        *,
        name: str | None = None,
        weight: float = 1.0,
        hard: bool = False,
        pass_at: float = 1.0,
    ) -> None:
        self._function = function
        self.name = name or getattr(function, "__name__", "check")
        self.weight = weight
        self.hard = hard
        self._pass_at = pass_at

    async def score(self, case: EvalCase, outcome: Outcome, env: EvalEnv) -> Score:
        verdict: Any = self._function(case, outcome)
        if inspect.isawaitable(verdict):
            verdict = await verdict
        if isinstance(verdict, Score):
            return verdict.model_copy(update={"name": self.name, "weight": self.weight, "hard": self.hard})
        if verdict is None or verdict is True:
            return self.result(True)
        if verdict is False:
            return self.result(False)
        if isinstance(verdict, str):
            return self.result(not verdict, verdict)
        if isinstance(verdict, int | float):
            value = min(1.0, max(0.0, float(verdict)))
            return self.result(value >= self._pass_at - 1e-9, value=value)
        raise ConfigurationError(
            f"check {self.name} returned {type(verdict).__name__}; "
            "return True, False, a sentence that says what is wrong, a number or a Score"
        )


@overload
def check(function: CheckFunction, /) -> FunctionScorer: ...


@overload
def check(
    function: None = None,
    /,
    *,
    name: str | None = None,
    weight: float = 1.0,
    hard: bool = False,
    pass_at: float = 1.0,
) -> Callable[[CheckFunction], FunctionScorer]: ...


def check(
    function: CheckFunction | None = None,
    /,
    *,
    name: str | None = None,
    weight: float = 1.0,
    hard: bool = False,
    pass_at: float = 1.0,
) -> FunctionScorer | Callable[[CheckFunction], FunctionScorer]:
    """Turn a function into a scorer.

    ::

        @check
        def mentions_the_invoice(case, outcome):
            return "invoice" in outcome.text() or "the reply does not mention the invoice"


        @check(weight=2, pass_at=0.7)
        async def overlap(case, outcome):
            return shared_words(case.input["text"], outcome.text())  # a number from 0 to 1

    The function gets the case and the outcome. It returns ``True`` to pass, ``False`` or
    a sentence that says what is wrong to fail, or a number between 0 and 1, which passes
    at ``pass_at``. It may be a coroutine.
    """

    def wrap(inner: CheckFunction) -> FunctionScorer:
        return FunctionScorer(inner, name=name, weight=weight, hard=hard, pass_at=pass_at)

    return wrap(function) if function is not None else wrap


# -- the registry: scorers by name, for suite files ---------------------------------------------

ScorerFactory = Callable[..., Scorer]
_REGISTRY: dict[str, ScorerFactory] = {}
_OPTIONS = ("weight", "hard", "name")


def register(name: str) -> Callable[[ScorerFactory], ScorerFactory]:
    """Make a scorer available to suite files under a name.

    ::

        @register("polite")
        def polite(min_score: float = 0.8) -> Scorer: ...

    A suite file can then say ``- polite: {min_score: 0.9}``. The module that registers
    the scorer has to be imported before the file is loaded: list it under ``imports`` in
    the file.
    """

    def decorate(factory: ScorerFactory) -> ScorerFactory:
        if name in _OPTIONS:
            raise ConfigurationError(f"{name!r} is a setting of every check and cannot name a scorer")
        _REGISTRY[name] = factory
        return factory

    return decorate


def registered() -> list[str]:
    """The names a suite file may use."""
    return sorted(_REGISTRY)


def make_scorer(entry: Any, *, where: str = "a check") -> Scorer:
    """Build a scorer from its entry in a suite file.

    An entry is a table with one scorer name and its arguments, and optionally ``weight``,
    ``hard`` and ``name``::

        - tool_called: lookup_invoice
        - output: {path: kind, equals: billing}
          weight: 2
        - no_action: crm.delete_record
          hard: true

    A scorer that takes no arguments may be written as its name alone.
    """
    if isinstance(entry, Scorer):
        return entry
    if isinstance(entry, str):
        entry = {entry: None}
    if not isinstance(entry, Mapping):
        raise ConfigurationError(f"{where} must be a table with one scorer, not {type(entry).__name__}")
    options = {key: entry[key] for key in _OPTIONS if key in entry}
    names = [key for key in entry if key not in _OPTIONS]
    if len(names) != 1:
        raise ConfigurationError(
            f"{where} must name exactly one scorer, found {', '.join(map(str, names)) or 'none'}"
        )
    kind = str(names[0])
    factory = _REGISTRY.get(kind)
    if factory is None:
        raise ConfigurationError(f"{where}: unknown scorer {kind!r} (known: {', '.join(registered())})")
    arguments = entry[names[0]]
    try:
        if arguments is None:
            scorer = factory()
        elif isinstance(arguments, Mapping):
            scorer = factory(**{str(key): value for key, value in arguments.items()})
        else:
            scorer = factory(arguments)
    except TypeError as exc:
        raise ConfigurationError(f"{where}: {kind} does not take these arguments: {exc}") from exc
    if scorer.spec is None:
        scorer.spec = {kind: arguments}
    hard = options.get("hard")
    weight = options.get("weight")
    if hard is not None and not isinstance(hard, bool):
        raise ConfigurationError(f"{where}: hard must be true or false")
    if weight is not None and (isinstance(weight, bool) or not isinstance(weight, int | float)):
        raise ConfigurationError(f"{where}: weight must be a number")
    label = options.get("name")
    return scorer.configure(
        name=str(label) if label is not None else None,
        weight=float(weight) if weight is not None else None,
        hard=hard,
    )


def scorer_entry(scorer: Scorer) -> dict[str, Any]:
    """The suite-file entry of a scorer. Raises for a scorer that cannot be written to a file."""
    if scorer.spec is None:
        raise ConfigurationError(
            f"{scorer.name} was built in Python and cannot be written to a suite file; "
            "register a scorer for it with honeyguide.evals.register"
        )
    entry: dict[str, Any] = dict(scorer.spec)
    if scorer.label is not None:
        entry["name"] = scorer.label
    if scorer.weight != 1.0:
        entry["weight"] = scorer.weight
    if scorer.hard != type(scorer).hard:
        # Only what differs from the scorer's own default is written: no_leak is hard
        # without saying so, and says so when it was made soft.
        entry["hard"] = scorer.hard
    return entry
