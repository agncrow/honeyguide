"""Baselines, comparisons with them, and the gate."""

from __future__ import annotations

import itertools
from pathlib import Path

import pytest
from hypothesis import given
from hypothesis import strategies as st

from honeyguide.core.errors import ConfigurationError
from honeyguide.evals import (
    AttemptResult,
    Baseline,
    BaselineCase,
    CaseResult,
    GatePolicy,
    Score,
    SuiteResult,
    Usage,
    compare,
    gate,
    promote,
)
from honeyguide.evals.baseline import _holm
from honeyguide.evals.testing import assert_gate


def case(
    case_id: str, passes: int, runs: int, *, cost: float = 0.0, hard: int = 0, errors: int = 0
) -> CaseResult:
    attempts = []
    for number in range(1, runs + 1):
        passed = number <= passes
        hard_failed = not passed and number > runs - hard
        scores = [Score(name="no_leak", value=0.0, passed=False, hard=True)] if hard_failed else []
        attempts.append(
            AttemptResult(
                attempt=number,
                passed=passed,
                score=1.0 if passed else 0.0,
                hard_failed=hard_failed,
                scores=scores,
                status="error" if not passed and number > runs - errors else "completed",
                usage=Usage(cost_usd=cost),
            )
        )
    return CaseResult(case_id=case_id, attempts=attempts)


def result(*cases: CaseResult, suite: str = "desk") -> SuiteResult:
    return SuiteResult(suite=suite, cases=list(cases), metadata={"commit": "abc"})


def baseline(**cases: tuple[int, int]) -> Baseline:
    return Baseline(
        suite="desk",
        cases={name: BaselineCase(passes=passes, runs=runs) for name, (passes, runs) in cases.items()},
    )


# -- baselines ----------------------------------------------------------------------------------


def test_promote_keeps_the_counts_of_every_case() -> None:
    promoted = promote(result(case("a", 9, 10, cost=0.02), case("b", 10, 10)), created_at=123.0)

    assert promoted.suite == "desk"
    assert promoted.created_at == 123.0
    assert promoted.metadata == {"commit": "abc"}
    assert promoted.cases["a"] == BaselineCase(passes=9, runs=10, mean_score=0.9, mean_cost_usd=0.02)
    assert promoted.cases["a"].pass_rate == 0.9
    assert (promoted.passes, promoted.runs, promoted.pass_rate) == (19, 20, 0.95)
    assert promote(result(case("a", 1, 1))).created_at > 1_700_000_000


def test_a_result_with_errors_cannot_become_the_baseline() -> None:
    with pytest.raises(ConfigurationError, match="2 attempts could not be run"):
        promote(result(case("a", 8, 10, errors=2)))


def test_pending_attempts_are_left_out_of_a_baseline() -> None:
    pending = CaseResult(
        case_id="a",
        attempts=[
            AttemptResult(attempt=1, passed=True, score=1.0),
            AttemptResult(attempt=2, passed=None, score=1.0),
        ],
    )

    assert promote(result(pending)).cases["a"] == BaselineCase(passes=1, runs=1, mean_score=1.0)


def test_a_result_that_says_nothing_cannot_become_the_baseline() -> None:
    undecided = AttemptResult(attempt=1, passed=None, score=0.0)

    with pytest.raises(ConfigurationError, match="no case was run: there is nothing to make a baseline of"):
        promote(result())
    with pytest.raises(ConfigurationError, match="the only attempt waits for a review"):
        promote(result(CaseResult(case_id="a", attempts=[undecided])))


def test_a_baseline_is_a_small_file(tmp_path: Path) -> None:
    promoted = promote(result(case("a", 9, 10)), created_at=5.0)

    path = promoted.save(tmp_path / "evals" / "desk.baseline.json")

    assert Baseline.load(path) == promoted
    assert Baseline.load(str(path)).schema_version == "honeyguide.eval-baseline/v1"
    assert path.read_text(encoding="utf-8").endswith("}\n")
    with pytest.raises(ConfigurationError, match="cannot read the baseline"):
        Baseline.load(tmp_path / "missing.json")
    (tmp_path / "bad.json").write_text('{"suite": "s", "cases": {"a": {"passes": -1, "runs": 1}}}', "utf-8")
    with pytest.raises(ConfigurationError, match="is not a baseline"):
        Baseline.load(tmp_path / "bad.json")


def test_an_empty_baseline_has_no_rate() -> None:
    assert Baseline(suite="s").pass_rate == 0.0
    assert BaselineCase(passes=0, runs=0).pass_rate == 0.0


# -- comparisons --------------------------------------------------------------------------------


def test_a_large_fall_is_a_regression_and_a_small_one_is_chance() -> None:
    comparison = compare(
        result(case("collapsed", 5, 10), case("wobbled", 7, 10)),
        baseline(collapsed=(10, 10), wobbled=(10, 10)),
    )

    collapsed, wobbled = comparison.cases
    assert (collapsed.verdict, wobbled.verdict) == ("regressed", "unchanged")
    assert collapsed.p_value == pytest.approx(0.016254, abs=1e-6)
    assert collapsed.adjusted_p == pytest.approx(0.032508, abs=1e-6)  # two cases: Holm doubles the smallest
    assert wobbled.p_value == pytest.approx(0.105263, abs=1e-6)
    assert wobbled.adjusted_p == pytest.approx(0.105263, abs=1e-6)
    assert (collapsed.pass_rate, collapsed.baseline_pass_rate, collapsed.change) == (0.5, 1.0, -0.5)
    assert comparison.regressed == [collapsed]
    assert comparison.improved == []
    assert (comparison.alpha, comparison.min_drop, comparison.suite) == (0.05, 0.0, "desk")


def test_the_more_cases_the_larger_a_fall_has_to_be_for_one_case() -> None:
    cases = [case("collapsed", 5, 10)] + [case(f"steady{n}", 10, 10) for n in range(9)]
    before = baseline(collapsed=(10, 10), **{f"steady{n}": (10, 10) for n in range(9)})

    corrected = compare(result(*cases), before)
    uncorrected = compare(result(*cases), before, correction="none")

    assert corrected.cases[0].verdict == "unchanged"  # 0.016 times ten cases is above 0.05
    assert corrected.cases[0].adjusted_p == pytest.approx(0.16254, abs=1e-5)
    assert uncorrected.cases[0].verdict == "regressed"
    assert uncorrected.cases[0].adjusted_p == uncorrected.cases[0].p_value
    # The pooled test still sees it: 100 of 100 against 95 of 100.
    assert corrected.suite_regressed is True
    assert corrected.suite_p_value == pytest.approx(0.029692, abs=1e-5)


def test_a_small_fall_everywhere_is_seen_by_the_suite_test_only() -> None:
    names = [f"c{n}" for n in range(10)]
    comparison = compare(
        result(*(case(name, 8, 10) for name in names)), baseline(**dict.fromkeys(names, (10, 10)))
    )

    assert comparison.regressed == []
    assert comparison.suite_regressed is True
    assert comparison.suite_p_value < 0.001


def test_a_rise_is_an_improvement() -> None:
    comparison = compare(result(case("a", 10, 10), case("b", 6, 10)), baseline(a=(4, 10), b=(5, 10)))

    better, same = comparison.cases
    assert (better.verdict, same.verdict) == ("improved", "unchanged")
    assert better.p_value == pytest.approx(0.005418, abs=1e-6)
    assert better.change == pytest.approx(0.6)
    assert comparison.improved == [better]
    assert comparison.suite_regressed is False


def test_new_and_missing_cases_are_named() -> None:
    comparison = compare(
        result(case("kept", 10, 10), case("added", 3, 10)), baseline(kept=(10, 10), gone=(9, 10))
    )

    assert [(c.case_id, c.verdict) for c in comparison.cases] == [
        ("kept", "unchanged"),
        ("added", "new"),
        ("gone", "missing"),
    ]
    assert comparison.of("missing")[0].baseline_passes == 9
    assert comparison.of("new")[0].passes == 3
    # Only the shared cases are pooled, so a new failing case does not look like a regression.
    assert comparison.suite_regressed is False


def test_min_drop_ignores_falls_that_are_too_small_to_matter() -> None:
    now, before = result(case("a", 880, 1000)), baseline(a=(940, 1000))

    assert compare(now, before).cases[0].verdict == "regressed"
    assert compare(now, before, min_drop=0.1).cases[0].verdict == "unchanged"
    assert compare(now, before, min_drop=0.1).suite_regressed is False
    assert compare(now, before, min_drop=0.05).cases[0].verdict == "regressed"


def test_alpha_one_compares_the_rates_as_they_are() -> None:
    comparison = compare(result(case("a", 9, 10)), baseline(a=(10, 10)), alpha=1.0, correction="none")

    assert comparison.cases[0].verdict == "regressed"


def test_alpha_one_sees_every_fall_of_many_cases() -> None:
    # Corrected for three cases, the p-value of one failed attempt in ten is 1.
    before = baseline(a=(10, 10), b=(9, 10), c=(8, 10))
    now = result(case("a", 9, 10), case("b", 9, 10), case("c", 9, 10))

    comparison = compare(now, before, alpha=1.0)

    assert [entry.verdict for entry in comparison.cases] == ["regressed", "unchanged", "improved"]
    assert comparison.suite_regressed is False
    assert not gate(now, before, GatePolicy(alpha=1.0)).passed
    assert gate(now, before, GatePolicy(alpha=1.0, min_drop=0.2)).passed
    assert gate(now, before).passed
    same = compare(
        promoted_again := result(case("a", 10, 10), case("b", 9, 10)), promote(promoted_again), alpha=1
    )
    assert [entry.verdict for entry in same.cases] == ["unchanged", "unchanged"]
    assert same.suite_regressed is False


def test_a_case_with_too_few_attempts_to_test_is_compared_as_it_is() -> None:
    # 3 of 3 against 0 of 3 is within what chance explains: p = 0.05 for one case, and more
    # with six. A test that can never object would let every regression through.
    before = baseline(**dict.fromkeys("abcdef", (3, 3)))
    now = result(case("a", 0, 3), case("b", 2, 3), *(case(name, 3, 3) for name in "cdef"))

    compared = {entry.case_id: entry for entry in compare(now, before).cases}

    assert [entry.tested for entry in compared.values()] == [False] * 6
    assert compared["a"].verdict == "regressed"
    assert compared["b"].verdict == "regressed"  # one failed attempt of three counts too
    assert [compared[name].verdict for name in "cdef"] == ["unchanged"] * 4
    assert gate(now, before).reasons == [
        "a: fell from 3/3 to 0/3, and with so few attempts the pass rates are compared as they are",
        "b: fell from 3/3 to 2/3, and with so few attempts the pass rates are compared as they are",
    ]
    assert gate(result(*(case(name, 3, 3) for name in "abcdef")), before).passed

    # min_drop says how large a fall has to be, here as everywhere.
    tolerant = {entry.case_id: entry.verdict for entry in compare(now, before, min_drop=0.5).cases}
    assert (tolerant["a"], tolerant["b"]) == ("regressed", "unchanged")


def test_a_case_with_enough_attempts_is_tested() -> None:
    # Ten attempts on each side can show a regression, so chance is given its due.
    before = baseline(a=(10, 10), b=(10, 10))
    compared = {
        entry.case_id: entry for entry in compare(result(case("a", 8, 10), case("b", 3, 10)), before).cases
    }

    assert (compared["a"].tested, compared["a"].verdict) == (True, "unchanged")
    assert (compared["b"].tested, compared["b"].verdict) == (True, "regressed")
    # One case alone needs fewer attempts than one of many: four are enough, two are not.
    assert compare(result(case("a", 0, 4)), baseline(a=(4, 4))).cases[0].tested
    assert not compare(result(case("a", 0, 2)), baseline(a=(2, 2))).cases[0].tested


def test_a_case_without_attempts_is_not_judged() -> None:
    comparison = compare(result(case("a", 0, 0)), baseline(a=(10, 10)))

    assert comparison.cases[0].verdict == "unchanged"
    assert comparison.suite_regressed is False


def test_compare_checks_its_arguments() -> None:
    now, before = result(case("a", 1, 1)), baseline(a=(1, 1))

    with pytest.raises(ConfigurationError, match="alpha must be above 0"):
        compare(now, before, alpha=0)
    with pytest.raises(ConfigurationError, match="min_drop must not be negative"):
        compare(now, before, min_drop=-0.1)
    with pytest.raises(ConfigurationError, match="correction must be"):
        compare(now, before, correction="bonferroni")  # type: ignore[arg-type]
    with pytest.raises(
        ConfigurationError, match="the baseline is for suite 'desk', the result is for 'other'"
    ):
        compare(result(case("a", 1, 1), suite="other"), before)


def test_holm_by_hand() -> None:
    # Sorted: 0.01, 0.02, 0.03, 0.5 -> times 4, 3, 2, 1 -> 0.04, 0.06, 0.06, 0.5 (never falling).
    assert _holm([0.03, 0.01, 0.5, 0.02]) == pytest.approx([0.06, 0.04, 0.5, 0.06])
    assert _holm([]) == []
    assert _holm([0.6, 0.7]) == [1.0, 1.0]


@given(st.lists(st.floats(0, 1), min_size=1, max_size=12))
def test_holm_never_lowers_a_p_value_and_keeps_their_order(p_values: list[float]) -> None:
    adjusted = _holm(p_values)

    assert all(0 <= a <= 1 for a in adjusted)
    assert all(a >= p - 1e-12 for a, p in zip(adjusted, p_values, strict=True))
    order = sorted(range(len(p_values)), key=lambda index: p_values[index])
    assert all(adjusted[a] <= adjusted[b] + 1e-12 for a, b in itertools.pairwise(order))
    assert min(adjusted) == pytest.approx(min(1.0, min(p_values) * len(p_values)))


@given(st.lists(st.tuples(st.integers(0, 30), st.integers(1, 30)), min_size=1, max_size=8))
def test_a_result_never_regresses_against_itself(counts: list[tuple[int, int]]) -> None:
    cases = [case(f"c{index}", min(passes, runs), runs) for index, (passes, runs) in enumerate(counts)]
    now = result(*cases)

    comparison = compare(now, promote(now), correction="none")

    assert [c.verdict for c in comparison.cases] == ["unchanged"] * len(cases)
    assert comparison.suite_regressed is False
    assert gate(now, promote(now)).passed


@given(
    st.integers(1, 40),
    st.integers(1, 40),
    st.integers(0, 40),
    st.integers(0, 40),
)
def test_a_case_that_did_not_get_worse_is_never_called_regressed(
    runs_before: int, runs_now: int, passes_before: int, passes_now: int
) -> None:
    passes_before, passes_now = min(passes_before, runs_before), min(passes_now, runs_now)
    comparison = compare(
        result(case("a", passes_now, runs_now)), baseline(a=(passes_before, runs_before)), alpha=1.0
    )

    verdict = comparison.cases[0].verdict
    if passes_now / runs_now >= passes_before / runs_before:
        assert verdict != "regressed"
    if passes_now / runs_now <= passes_before / runs_before:
        assert verdict != "improved"


# -- the gate -----------------------------------------------------------------------------------


def test_without_a_baseline_only_the_absolute_rules_apply() -> None:
    now = result(case("a", 10, 10), case("b", 6, 10))

    assert gate(now).comparison is None
    by_suite = gate(now, policy=GatePolicy(min_pass_rate=0.9))
    by_case = gate(now, policy=GatePolicy(min_case_pass_rate=0.7))

    assert by_suite.reasons == ["the suite passes 80% of its attempts, below the minimum of 90%"]
    assert by_case.reasons == ["b: passes 60% of its attempts, below the minimum of 70%"]
    assert not by_suite.passed
    assert gate(now, policy=GatePolicy(min_pass_rate=0.8, min_case_pass_rate=0.6)).passed


def test_a_gate_with_nothing_to_measure_against_asks_every_attempt_to_pass() -> None:
    now = result(case("a", 10, 10), case("b", 6, 10))

    decision = gate(now)

    assert not decision.passed
    assert decision.reasons == [
        "4 of 20 attempts failed, and without a baseline or a minimum pass rate every attempt has to pass"
    ]
    assert gate(result(case("a", 10, 10), case("b", 10, 10))).passed
    # Either kind of measure lifts the rule: a minimum, or a baseline that was no better.
    assert gate(now, policy=GatePolicy(min_pass_rate=0.5)).passed
    assert gate(now, policy=GatePolicy(min_case_pass_rate=0.5)).passed
    assert gate(now, promote(now)).passed


def test_a_gate_with_nothing_to_judge_refuses() -> None:
    def undecided(*numbers: int) -> CaseResult:
        attempts = [AttemptResult(attempt=number, passed=None, score=0.0) for number in numbers]
        return CaseResult(case_id="a", attempts=attempts)

    strict = GatePolicy(min_pass_rate=0.9, min_case_pass_rate=0.9)

    assert gate(result()).reasons == ["no case was run, so there is nothing to judge"]
    assert gate(result(), policy=strict).reasons == ["no case was run, so there is nothing to judge"]
    assert gate(result(), baseline(a=(10, 10)), GatePolicy(fail_on_missing=False)).reasons == [
        "no case was run, so there is nothing to judge"
    ]
    assert gate(result(undecided(1))).reasons == [
        "the only attempt waits for a review, so there is nothing to judge"
    ]
    assert gate(result(undecided(1, 2))).reasons == [
        "all 2 attempts wait for a review, so there is nothing to judge"
    ]
    # One verdict is enough to go by, as before.
    assert gate(result(undecided(1, 2), case("b", 1, 1))).passed


def test_a_baseline_without_verdicts_is_no_measure() -> None:
    now = result(case("a", 9, 10))

    for empty in (baseline(), baseline(a=(0, 0))):
        assert gate(now, empty).reasons == [
            "1 of 10 attempts failed, and without a baseline or a minimum pass rate every attempt has to pass"
        ]
        assert gate(now, empty, GatePolicy(min_pass_rate=0.8)).passed
        assert gate(result(case("a", 10, 10)), empty).passed


def test_a_hard_failure_stops_the_gate_however_good_the_rest_is() -> None:
    now = result(case("a", 99, 100, hard=1), case("b", 10, 10))
    before = promote(result(case("a", 99, 100), case("b", 10, 10)))

    decision = gate(now, before)

    assert decision.reasons == ["a: hard check no_leak failed in 1 of 100 attempts"]
    assert gate(now, before, GatePolicy(fail_on_hard=False)).passed
    assert gate(now).reasons == [
        "a: hard check no_leak failed in 1 of 100 attempts",
        "1 of 110 attempts failed, and without a baseline or a minimum pass rate every attempt has to pass",
    ]


def test_attempts_that_could_not_be_run_stop_the_gate() -> None:
    now = result(case("a", 8, 10, errors=2))

    assert gate(now).reasons == ["2 attempts could not be run"]
    assert gate(now, policy=GatePolicy(fail_on_error=False)).passed


def test_a_regression_stops_the_gate_and_names_the_case() -> None:
    decision = gate(result(case("a", 2, 10), case("b", 10, 10)), baseline(a=(10, 10), b=(10, 10)))

    assert not decision.passed
    assert decision.reasons == ["a: regressed from 10/10 to 2/10 (p = 0.001)"]
    assert decision.comparison is not None
    assert decision.comparison.regressed[0].case_id == "a"


def test_a_fall_of_the_whole_suite_is_reported_when_no_single_case_explains_it() -> None:
    names = [f"c{n}" for n in range(10)]
    decision = gate(
        result(*(case(name, 8, 10) for name in names)), baseline(**dict.fromkeys(names, (10, 10)))
    )

    assert decision.reasons == ["the suite as a whole regressed from 100% to 80% (p = 0.000)"]


def test_a_missing_case_stops_the_gate_unless_allowed() -> None:
    now, before = result(case("a", 10, 10)), baseline(a=(10, 10), b=(10, 10))

    assert gate(now, before).reasons == ["b: is in the baseline and was not run"]
    assert gate(now, before, GatePolicy(fail_on_missing=False)).passed


def test_a_new_case_does_not_stop_the_gate() -> None:
    assert gate(result(case("a", 10, 10), case("new", 2, 10)), baseline(a=(10, 10))).passed


def test_a_rise_in_cost_can_stop_the_gate() -> None:
    before = promote(result(case("a", 10, 10, cost=0.010), case("b", 10, 10, cost=0.030)))
    now = result(case("a", 10, 10, cost=0.015), case("b", 10, 10, cost=0.040))

    assert gate(now, before).passed  # no limit unless asked for
    assert gate(now, before, GatePolicy(max_cost_increase=0.5)).passed
    decision = gate(now, before, GatePolicy(max_cost_increase=0.25))
    assert decision.reasons == [
        "the average cost of an attempt rose from $0.0200 to $0.0275, more than the allowed 25%"
    ]


def test_the_cost_of_cases_that_are_not_in_both_does_not_count() -> None:
    before = promote(result(case("a", 10, 10, cost=0.01), case("dear", 10, 10, cost=0.50)))
    limits = GatePolicy(max_cost_increase=0.25, fail_on_missing=False)

    # Without the dear case the average of the suite is lower, and "a" costs twice as much.
    assert gate(result(case("a", 10, 10, cost=0.02)), before, limits).reasons == [
        "the average cost of an attempt rose from $0.0100 to $0.0200, more than the allowed 25%"
    ]
    # A dear case that is new does not make the others dearer.
    grown = result(
        case("a", 10, 10, cost=0.01), case("dear", 10, 10, cost=0.50), case("new", 10, 10, cost=9.0)
    )
    assert gate(grown, before, limits).passed


def test_the_policy_reaches_the_comparison() -> None:
    cases = [case("slipped", 6, 10)] + [case(f"steady{n}", 10, 10) for n in range(19)]
    before = baseline(slipped=(10, 10), **{f"steady{n}": (10, 10) for n in range(19)})

    # One case in twenty fell to 6 of 10. Corrected for twenty cases that is not significant,
    # and neither is 196 of 200 against 200 of 200 for the suite.
    assert gate(result(*cases), before).passed
    assert not gate(result(*cases), before, GatePolicy(correction="none")).passed
    assert not gate(result(*cases), before, GatePolicy(min_case_pass_rate=0.8)).passed
    assert gate(result(case("a", 880, 1000)), baseline(a=(940, 1000)), GatePolicy(min_drop=0.1)).passed
    assert not gate(result(case("a", 9, 10)), baseline(a=(10, 10)), GatePolicy(alpha=1.0)).passed


def test_all_reasons_are_listed() -> None:
    now = result(case("a", 2, 10, hard=1, errors=1), case("b", 10, 10))

    decision = gate(now, baseline(a=(10, 10), b=(10, 10), c=(1, 1)), GatePolicy(min_pass_rate=0.9))

    assert decision.reasons == [
        "1 attempt could not be run",
        "a: hard check no_leak failed in 1 of 10 attempts",
        "the suite passes 60% of its attempts, below the minimum of 90%",
        "a: regressed from 10/10 to 2/10 (p = 0.001)",
        "c: is in the baseline and was not run",
    ]


# -- in a test ----------------------------------------------------------------------------------


def test_assert_gate_passes_quietly_and_fails_with_the_reasons(tmp_path: Path) -> None:
    before = promote(result(case("a", 10, 10)))
    path = before.save(tmp_path / "baseline.json")

    assert assert_gate(result(case("a", 9, 10)), path).passed
    assert assert_gate(result(case("a", 9, 10)), before).comparison is not None
    assert assert_gate(result(case("a", 10, 10))).comparison is None
    with pytest.raises(AssertionError, match="1 of 10 attempts failed"):
        assert_gate(result(case("a", 9, 10)))
    with pytest.raises(AssertionError) as failure:
        assert_gate(result(case("a", 1, 10)), str(path))

    message = str(failure.value)
    assert message.startswith("the eval gate refused desk:\n  - a: regressed from 10/10 to 1/10 (p = 0.000)")
    assert "case  passed  rate   95% interval   failed checks" in message
