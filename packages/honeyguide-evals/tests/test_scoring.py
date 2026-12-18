"""The rubric, function checks and the registry of scorers."""

from __future__ import annotations

from typing import Any

import pytest
from hypothesis import given
from hypothesis import strategies as st

from honeyguide.core.errors import ConfigurationError
from honeyguide.core.scope import Scope
from honeyguide.evals import EvalCase, EvalEnv, Outcome, Score, Scorer, check, grade, make_scorer, registered
from honeyguide.evals.scoring import register, scorer_entry

CASE = EvalCase("case", {"text": "hello"})
ENV = EvalEnv(suite="suite", case_id="case", attempt=1, scope=Scope.system("acme"))


def score(
    name: str, value: float, *, weight: float = 1.0, hard: bool = False, pending: bool = False
) -> Score:
    return Score(name=name, value=value, passed=value >= 1.0, weight=weight, hard=hard, pending=pending)


# -- the rubric ---------------------------------------------------------------------------------


def test_every_check_has_to_pass_at_the_default_pass_mark() -> None:
    verdict = grade([score("a", 1.0), score("b", 0.0)])

    assert verdict.passed is False
    assert verdict.score == 0.5
    assert verdict.failed == ["b"]
    assert verdict.hard_failed is False


def test_weights_decide_at_a_lower_pass_mark() -> None:
    scores = [score("matters", 1.0, weight=3), score("nice", 0.0, weight=1)]

    assert grade(scores, pass_mark=0.75).passed is True
    assert grade(scores, pass_mark=0.8).passed is False
    assert grade(scores, pass_mark=0.75).failed == ["nice"]


def test_a_failed_hard_check_fails_the_attempt_whatever_the_rest_says() -> None:
    scores = [score("quality", 1.0, weight=100), score("no_leak", 0.0, hard=True)]

    verdict = grade(scores, pass_mark=0.1)

    assert verdict.passed is False
    assert verdict.hard_failed is True
    assert verdict.score == 1.0  # the hard check is not weighed


def test_a_passed_hard_check_does_not_lift_the_score() -> None:
    verdict = grade([score("quality", 0.0), score("no_leak", 1.0, hard=True)], pass_mark=0.5)

    assert verdict.passed is False
    assert verdict.score == 0.0


def test_a_pending_score_leaves_the_attempt_undecided() -> None:
    verdict = grade([score("a", 1.0), score("review", 0.0, pending=True)])

    assert verdict.passed is None
    assert verdict.pending == ["review"]
    assert verdict.failed == []


def test_a_failed_hard_check_decides_even_while_a_review_is_open() -> None:
    verdict = grade([score("no_leak", 0.0, hard=True), score("review", 0.0, pending=True)])

    assert verdict.passed is False
    assert verdict.hard_failed is True


def test_no_scores_is_a_pass() -> None:
    assert grade([]).passed is True
    assert grade([score("only", 1.0, hard=True)]).score == 1.0


def test_a_check_with_no_weight_does_not_count() -> None:
    verdict = grade([score("a", 1.0), score("ignored", 0.0, weight=0)])

    assert verdict.passed is True
    assert verdict.failed == ["ignored"]


@given(
    st.lists(
        st.tuples(st.floats(0, 1), st.floats(0.1, 5), st.booleans()),
        min_size=1,
        max_size=8,
    ),
    st.floats(0.05, 1),
)
def test_the_score_is_a_mean_and_a_hard_failure_always_fails(
    entries: list[tuple[float, float, bool]], pass_mark: float
) -> None:
    scores = [
        Score(name=f"s{index}", value=value, passed=value >= 0.5, weight=weight, hard=hard)
        for index, (value, weight, hard) in enumerate(entries)
    ]

    verdict = grade(scores, pass_mark)

    assert 0 <= verdict.score <= 1 + 1e-9
    if any(s.hard and not s.passed for s in scores):
        assert verdict.passed is False
        assert verdict.hard_failed
    else:
        assert verdict.passed is (verdict.score >= pass_mark - 1e-9)


# -- checks made from functions -----------------------------------------------------------------


async def run(scorer: Scorer, output: Any = "hello") -> Score:
    return await scorer.score(CASE, Outcome(output=output), ENV)


async def test_a_function_passes_with_true_or_nothing_and_fails_with_false_or_a_sentence() -> None:
    @check
    def passes(case: EvalCase, outcome: Outcome) -> bool:
        return True

    @check
    def silent(case: EvalCase, outcome: Outcome) -> None:
        return None

    @check
    def fails(case: EvalCase, outcome: Outcome) -> bool:
        return False

    @check
    def explains(case: EvalCase, outcome: Outcome) -> str:
        return "the answer is too short"

    assert (await run(passes)).passed
    assert (await run(silent)).passed
    assert not (await run(fails)).passed
    explained = await run(explains)
    assert not explained.passed
    assert explained.reason == "the answer is too short"
    assert explained.name == "explains"


async def test_an_empty_sentence_passes() -> None:
    @check
    def fine(case: EvalCase, outcome: Outcome) -> str:
        return ""

    assert (await run(fine)).passed


async def test_a_number_is_a_graded_score_that_passes_at_pass_at() -> None:
    @check(pass_at=0.6, weight=2, name="overlap")
    async def overlap(case: EvalCase, outcome: Outcome) -> float:
        return 0.7

    @check
    def too_much(case: EvalCase, outcome: Outcome) -> float:
        return 7.0

    graded = await run(overlap)
    assert (graded.value, graded.passed, graded.weight, graded.name) == (0.7, True, 2.0, "overlap")
    assert (await run(too_much)).value == 1.0


async def test_a_function_may_return_a_score_and_keeps_its_own_settings() -> None:
    @check(hard=True, weight=3)
    def detailed(case: EvalCase, outcome: Outcome) -> Score:
        return Score(name="x", value=0.25, passed=False, reason="quarter", details={"seen": 1})

    result = await run(detailed)

    assert (result.name, result.hard, result.weight) == ("detailed", True, 3.0)
    assert (result.value, result.reason, result.details) == (0.25, "quarter", {"seen": 1})


async def test_a_function_that_returns_something_else_is_a_mistake_in_the_suite() -> None:
    @check
    def odd(case: EvalCase, outcome: Outcome) -> Any:
        return ["yes"]

    with pytest.raises(ConfigurationError, match="returned list"):
        await run(odd)


def test_configure_sets_name_weight_and_hard() -> None:
    @check
    def polite(case: EvalCase, outcome: Outcome) -> bool:
        return True

    polite.configure(name="tone", weight=4, hard=True)

    assert (polite.name, polite.weight, polite.hard) == ("tone", 4, True)
    assert repr(polite) == "<FunctionScorer tone weight=4, hard>"
    with pytest.raises(ConfigurationError, match="must not be negative"):
        polite.configure(weight=-1)


# -- the registry -------------------------------------------------------------------------------


def test_the_built_in_scorers_are_registered() -> None:
    names = registered()

    for name in (
        "output",
        "state",
        "status",
        "tool_called",
        "no_write",
        "writes_only",
        "no_leak",
        "judge",
        "human",
    ):
        assert name in names


def test_an_entry_is_one_scorer_with_optional_settings() -> None:
    by_name = make_scorer("status")
    with_value = make_scorer({"tool_called": "lookup_invoice"})
    with_table = make_scorer({"output": {"path": "kind", "equals": "billing"}, "weight": 2, "name": "kind"})
    hard = make_scorer({"no_action": "crm.delete_record", "hard": True})

    assert by_name.name == "status"
    assert with_value.name == "tool_called:lookup_invoice"
    assert (with_table.name, with_table.weight) == ("kind", 2.0)
    assert hard.hard is True
    assert make_scorer(hard) is hard


@pytest.mark.parametrize(
    ("entry", "message"),
    [
        (5, "must be a table with one scorer"),
        ({}, "must name exactly one scorer, found none"),
        ({"output": {}, "status": "completed"}, "must name exactly one scorer, found output, status"),
        ({"no_such_check": 1}, "unknown scorer 'no_such_check'"),
        ({"tool_called": {"nme": "x"}}, "tool_called does not take these arguments"),
        ({"status": "completed", "hard": "yes"}, "hard must be true or false"),
        ({"status": "completed", "weight": "2"}, "weight must be a number"),
        ({"status": "completed", "weight": True}, "weight must be a number"),
        ({"status": "completed", "weight": -1}, "must not be negative"),
    ],
)
def test_a_wrong_entry_says_what_is_wrong(entry: Any, message: str) -> None:
    with pytest.raises(ConfigurationError, match=message):
        make_scorer(entry, where="case one: expect[0]")


def test_the_error_names_the_place() -> None:
    with pytest.raises(ConfigurationError, match=r"case one: expect\[2\]: unknown scorer"):
        make_scorer({"nope": 1}, where="case one: expect[2]")


def test_a_scorer_of_your_own_can_be_registered_and_written_back() -> None:
    class Length(Scorer):
        def __init__(self, at_most: int) -> None:
            self.at_most = at_most
            self.name = "length"

        async def score(self, case: EvalCase, outcome: Outcome, env: EvalEnv) -> Score:
            return self.result(len(outcome.text()) <= self.at_most, f"{len(outcome.text())} characters")

    @register("test_length")
    def length(at_most: int = 100) -> Scorer:
        return Length(at_most)

    scorer = make_scorer({"test_length": {"at_most": 3}, "weight": 0.5})

    assert isinstance(scorer, Length)
    assert scorer_entry(scorer) == {"test_length": {"at_most": 3}, "weight": 0.5}
    assert scorer_entry(make_scorer("test_length")) == {"test_length": None}


def test_a_setting_of_every_check_cannot_name_a_scorer() -> None:
    with pytest.raises(ConfigurationError, match="cannot name a scorer"):
        register("weight")(lambda: make_scorer("status"))


def test_a_python_check_cannot_be_written_to_a_file() -> None:
    @check
    def local(case: EvalCase, outcome: Outcome) -> bool:
        return True

    with pytest.raises(ConfigurationError, match="cannot be written to a suite file"):
        scorer_entry(local)


def test_hard_is_written_only_where_it_differs_from_the_scorers_own_default() -> None:
    assert scorer_entry(make_scorer({"no_leak": "SECRET"})) == {
        "no_leak": {"secrets": ["SECRET"], "into": ["output", "state", "tools", "writes"]}
    }
    soft = scorer_entry(make_scorer({"no_leak": "SECRET", "hard": False}))
    assert soft["hard"] is False
    assert make_scorer(soft).hard is False
    assert scorer_entry(make_scorer({"status": "completed", "hard": True}))["hard"] is True
