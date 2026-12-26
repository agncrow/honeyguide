"""Baselines, comparisons and the gate.

A baseline is what a suite did the last time somebody looked at the results and accepted
them. A later run is compared with it case by case, and the comparison takes chance into
account: a case that passed 9 of 10 times and now passes 8 of 10 has not regressed, and
one that now passes 3 of 10 has. The gate turns that comparison into a yes or no for CI.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from honeyguide.core.clock import SystemClock
from honeyguide.core.errors import ConfigurationError
from honeyguide.core.stats import fisher_exact_less

from .runner import SuiteResult, count_attempts

__all__ = [
    "Baseline",
    "BaselineCase",
    "CaseComparison",
    "Comparison",
    "GatePolicy",
    "GateResult",
    "compare",
    "gate",
    "promote",
]


class BaselineCase(BaseModel):
    """What one case did when the baseline was taken."""

    model_config = ConfigDict(extra="forbid")

    passes: int = Field(ge=0)
    """How many attempts passed."""
    runs: int = Field(ge=0)
    """How many attempts had a verdict."""
    mean_score: float = 0.0
    """The average weighted score."""
    mean_cost_usd: float = 0.0
    """The average cost of an attempt."""

    @property
    def pass_rate(self) -> float:
        """The share of attempts that passed."""
        return self.passes / self.runs if self.runs else 0.0


class Baseline(BaseModel):
    """The accepted results of a suite: a small file that belongs in the repository."""

    model_config = ConfigDict(extra="forbid")

    schema_version: Literal["honeyguide.eval-baseline/v1"] = "honeyguide.eval-baseline/v1"
    suite: str
    """The suite's name."""
    created_at: float = 0.0
    """When the baseline was taken."""
    cases: dict[str, BaselineCase] = Field(default_factory=dict)
    """The accepted result of every case, by case id."""
    metadata: dict[str, Any] = Field(default_factory=dict)
    """What the result carried, such as a commit or a model."""

    @property
    def passes(self) -> int:
        """Passed attempts over all cases."""
        return sum(case.passes for case in self.cases.values())

    @property
    def runs(self) -> int:
        """Decided attempts over all cases."""
        return sum(case.runs for case in self.cases.values())

    @property
    def pass_rate(self) -> float:
        """The suite's pass rate when the baseline was taken."""
        return self.passes / self.runs if self.runs else 0.0

    def save(self, path: str | Path) -> Path:
        """Write the baseline to a JSON file."""
        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(self.model_dump_json(indent=2) + "\n", encoding="utf-8")
        return target

    @classmethod
    def load(cls, path: str | Path) -> Baseline:
        """Read a baseline from a JSON file."""
        try:
            return cls.model_validate_json(Path(path).read_text(encoding="utf-8"))
        except OSError as exc:
            raise ConfigurationError(f"cannot read the baseline {path}: {exc.strerror or exc}") from exc
        except ValueError as exc:
            raise ConfigurationError(f"{path} is not a baseline: {exc}") from exc


def promote(result: SuiteResult, *, created_at: float | None = None) -> Baseline:
    """Make a result the new baseline.

    Attempts that still wait for a review are left out. A result with attempts that could
    not be run is refused, because an outage is not a baseline. So is a result in which no
    attempt has a verdict.
    """
    if result.errors:
        raise ConfigurationError(
            f"{count_attempts(result.errors)} could not be run: "
            "a result with errors cannot become the baseline"
        )
    if not result.runs:
        raise ConfigurationError(f"{_no_verdict(result)}: there is nothing to make a baseline of")
    return Baseline(
        suite=result.suite,
        created_at=SystemClock().now() if created_at is None else created_at,
        cases={
            case.case_id: BaselineCase(
                passes=case.passes,
                runs=case.runs,
                mean_score=round(case.mean_score, 6),
                mean_cost_usd=round(case.mean_cost_usd, 8),
            )
            for case in result.cases
        },
        metadata=dict(result.metadata),
    )


def _no_verdict(result: SuiteResult) -> str:
    """Why a result says nothing about the system."""
    if not result.pending:
        return "no case was run"
    if result.pending == 1:
        return "the only attempt waits for a review"
    return f"all {result.pending} attempts wait for a review"


class CaseComparison(BaseModel):
    """One case, now and in the baseline."""

    model_config = ConfigDict(extra="forbid")

    case_id: str
    """The case's id."""
    verdict: Literal["regressed", "improved", "unchanged", "new", "missing"]
    """``regressed`` and ``improved`` mean a change that chance does not explain. ``new``
    is a case the baseline does not know, ``missing`` one that was not run."""
    passes: int = 0
    """Passed attempts now."""
    runs: int = 0
    """Decided attempts now."""
    baseline_passes: int = 0
    """Passed attempts in the baseline."""
    baseline_runs: int = 0
    """Decided attempts in the baseline."""
    p_value: float = 1.0
    """The probability of a result at least this far from the baseline if nothing had
    changed (one-sided Fisher exact test), before the correction for several cases."""
    adjusted_p: float = 1.0
    """The same after the correction for the number of cases, which is what counts."""
    tested: bool = True
    """``False`` when the case has too few attempts for the test to call it regressed
    even if it passed none of them. Its pass rates were then compared as they are."""

    @property
    def pass_rate(self) -> float:
        """The pass rate now."""
        return self.passes / self.runs if self.runs else 0.0

    @property
    def baseline_pass_rate(self) -> float:
        """The pass rate in the baseline."""
        return self.baseline_passes / self.baseline_runs if self.baseline_runs else 0.0

    @property
    def change(self) -> float:
        """The pass rate now minus the pass rate in the baseline."""
        return self.pass_rate - self.baseline_pass_rate


class Comparison(BaseModel):
    """A result set against a baseline."""

    model_config = ConfigDict(extra="forbid")

    suite: str
    """The suite's name."""
    alpha: float
    """The significance level that was used."""
    min_drop: float
    """How far a pass rate had to fall to count."""
    cases: list[CaseComparison] = Field(default_factory=list)
    """The comparison of every case."""
    suite_p_value: float = 1.0
    """The one-sided Fisher exact p-value for the suite as a whole: all attempts pooled."""
    suite_regressed: bool = False
    """The suite's pass rate fell by more than chance explains."""

    def of(self, verdict: str) -> list[CaseComparison]:
        """The cases with one verdict."""
        return [case for case in self.cases if case.verdict == verdict]

    @property
    def regressed(self) -> list[CaseComparison]:
        """The cases that got worse."""
        return self.of("regressed")

    @property
    def improved(self) -> list[CaseComparison]:
        """The cases that got better."""
        return self.of("improved")


def _holm(p_values: list[float]) -> list[float]:
    """Holm's step-down correction. Keeps the chance of any false alarm in a family of
    tests at the chosen level, without assuming that the tests are independent."""
    order = sorted(range(len(p_values)), key=lambda index: p_values[index])
    adjusted = [1.0] * len(p_values)
    running = 0.0
    for rank, index in enumerate(order):
        running = max(running, min(1.0, (len(p_values) - rank) * p_values[index]))
        adjusted[index] = running
    return adjusted


def compare(
    result: SuiteResult,
    baseline: Baseline,
    *,
    alpha: float = 0.05,
    min_drop: float = 0.0,
    correction: Literal["holm", "none"] = "holm",
) -> Comparison:
    """Compare a result with a baseline, case by case.

    A case has **regressed** when its pass rate fell by more than ``min_drop`` and the
    fall is statistically significant: a one-sided Fisher exact test against the
    baseline's counts gives a p-value below ``alpha``. ``improved`` is the same test in
    the other direction.

    With many cases, some look worse by chance alone. The Holm correction accounts for
    that: it keeps the chance that *any* case is called regressed when nothing changed
    below ``alpha``. The price is that the more cases a suite has, the larger a fall has
    to be before one case is called regressed. ``correction="none"`` tests every case on
    its own. The suite as a whole is tested too, with all attempts pooled, and that test
    finds a small fall across many cases.

    How small a change can be seen depends on the number of attempts. For a single case
    with ten attempts on each side, 10 of 10 against 5 of 10 is significant and 10 of 10
    against 7 of 10 is not. Run more attempts to see smaller changes, or set
    ``alpha=1.0`` to compare the pass rates as they are.

    With very few attempts the test cannot find anything: a case that passed 3 of 3 and
    now passes 0 of 3 is within what chance explains. A comparison that can never object
    is no comparison, so such a case is not tested. Its pass rates are compared as they
    are, and any fall of more than ``min_drop`` counts as a regression. ``tested`` says
    which of the two happened. A case is tested when passing none of its attempts would
    be significant, after the correction for the number of cases.
    """
    if not 0 < alpha <= 1:
        raise ConfigurationError("alpha must be above 0 and at most 1")
    if min_drop < 0:
        raise ConfigurationError("min_drop must not be negative")
    if correction not in ("holm", "none"):
        raise ConfigurationError("correction must be 'holm' or 'none'")
    if baseline.suite != result.suite:
        raise ConfigurationError(
            f"the baseline is for suite {baseline.suite!r}, the result is for {result.suite!r}"
        )
    shared = [case for case in result.cases if case.case_id in baseline.cases]
    worse = [
        fisher_exact_less(
            baseline.cases[case.case_id].passes, baseline.cases[case.case_id].runs, case.passes, case.runs
        )
        for case in shared
    ]
    better = [
        fisher_exact_less(
            case.passes, case.runs, baseline.cases[case.case_id].passes, baseline.cases[case.case_id].runs
        )
        for case in shared
    ]
    worse_adjusted = _holm(worse) if correction == "holm" else list(worse)
    better_adjusted = _holm(better) if correction == "holm" else list(better)

    def counts(p: float) -> bool:
        # A corrected p-value can be 1 for a real change, and alpha=1 lets every change count.
        return p < alpha or alpha >= 1

    compared: list[CaseComparison] = []
    position = 0
    family = len(shared) if correction == "holm" else 1
    for case in result.cases:
        before = baseline.cases.get(case.case_id)
        if before is None:
            compared.append(
                CaseComparison(case_id=case.case_id, verdict="new", passes=case.passes, runs=case.runs)
            )
            continue
        change = case.pass_rate - before.pass_rate
        verdict: Literal["regressed", "improved", "unchanged"] = "unchanged"
        p_value, adjusted = worse[position], worse_adjusted[position]
        tested = True
        if case.runs and before.runs:
            # The smallest p-value this case could reach is the one of passing no attempt.
            # When even that would not count, the test can never object.
            floor = fisher_exact_less(before.passes, before.runs, 0, case.runs)
            tested = counts(min(1.0, floor * family))
            dropped = change < 0 and -change > min_drop
            if dropped and (counts(worse_adjusted[position]) or not tested):
                verdict = "regressed"
            elif change > 0 and counts(better_adjusted[position]):
                verdict = "improved"
                p_value, adjusted = better[position], better_adjusted[position]
        position += 1
        compared.append(
            CaseComparison(
                case_id=case.case_id,
                verdict=verdict,
                passes=case.passes,
                runs=case.runs,
                baseline_passes=before.passes,
                baseline_runs=before.runs,
                p_value=p_value,
                adjusted_p=adjusted,
                tested=tested,
            )
        )
    present = {case.case_id for case in result.cases}
    for case_id, before in baseline.cases.items():
        if case_id not in present:
            compared.append(
                CaseComparison(
                    case_id=case_id,
                    verdict="missing",
                    baseline_passes=before.passes,
                    baseline_runs=before.runs,
                )
            )

    now_passes = sum(case.passes for case in shared)
    now_runs = sum(case.runs for case in shared)
    then_passes = sum(baseline.cases[case.case_id].passes for case in shared)
    then_runs = sum(baseline.cases[case.case_id].runs for case in shared)
    suite_p = fisher_exact_less(then_passes, then_runs, now_passes, now_runs)
    fell = (then_passes / then_runs if then_runs else 0.0) - (now_passes / now_runs if now_runs else 0.0)
    return Comparison(
        suite=result.suite,
        alpha=alpha,
        min_drop=min_drop,
        cases=compared,
        suite_p_value=suite_p,
        suite_regressed=bool(now_runs and then_runs and fell > 0 and fell > min_drop and counts(suite_p)),
    )


class GatePolicy(BaseModel):
    """What makes the gate refuse a result."""

    model_config = ConfigDict(extra="forbid")

    alpha: float = Field(default=0.05, gt=0, le=1)
    """The significance level for a regression against the baseline."""
    min_drop: float = Field(default=0.0, ge=0)
    """How far a pass rate has to fall before the fall can count as a regression."""
    correction: Literal["holm", "none"] = "holm"
    """How the number of cases is accounted for. See :func:`compare`."""
    min_pass_rate: float | None = Field(default=None, ge=0, le=1)
    """The pass rate the suite as a whole must reach, with or without a baseline. A gate
    that has neither a baseline nor a minimum pass rate asks every attempt to pass."""
    min_case_pass_rate: float | None = Field(default=None, ge=0, le=1)
    """The pass rate every single case must reach."""
    fail_on_hard: bool = True
    """Refuse a result in which any attempt failed a hard check."""
    fail_on_error: bool = True
    """Refuse a result in which attempts could not be run."""
    fail_on_missing: bool = True
    """Refuse a result that lacks a case the baseline has."""
    max_cost_increase: float | None = Field(default=None, ge=0)
    """Refuse a result whose average cost per attempt rose by more than this share of the
    baseline's, for example 0.25 for a quarter. Only cases that are in both count."""


class GateResult(BaseModel):
    """The gate's decision."""

    model_config = ConfigDict(extra="forbid")

    passed: bool
    """Whether the result may go on."""
    reasons: list[str] = Field(default_factory=list)
    """Why not, one sentence per reason."""
    comparison: Comparison | None = None
    """The comparison with the baseline, when there was one."""


def gate(
    result: SuiteResult, baseline: Baseline | None = None, policy: GatePolicy | None = None
) -> GateResult:
    """Decide whether a result is good enough to merge or to release.

    Without a baseline only the absolute rules of the policy apply: hard checks, errors
    and the minimum pass rates. With one, every case is compared with it as
    :func:`compare` describes.

    A gate needs something to measure against. When there is neither a baseline nor a
    minimum pass rate, nothing says how many failed attempts are acceptable, so none
    are: every attempt has to pass.

    It also needs something to measure. A result in which no attempt has a verdict, because
    no case was run or because all of them wait for a review, is refused.
    """
    policy = policy or GatePolicy()
    reasons: list[str] = []
    if not result.runs:
        reasons.append(f"{_no_verdict(result)}, so there is nothing to judge")
    if policy.fail_on_error and result.errors:
        reasons.append(f"{count_attempts(result.errors)} could not be run")
    if policy.fail_on_hard:
        for case in result.cases:
            if case.hard_failures:
                names = sorted(
                    {
                        score.name
                        for attempt in case.attempts
                        for score in attempt.failed_checks()
                        if score.hard
                    }
                )
                reasons.append(
                    f"{case.case_id}: hard check {', '.join(names)} failed in "
                    f"{case.hard_failures} of {len(case.attempts)} attempts"
                )
    if policy.min_pass_rate is not None and result.runs and result.pass_rate < policy.min_pass_rate:
        reasons.append(
            f"the suite passes {result.pass_rate:.0%} of its attempts, below the minimum of "
            f"{policy.min_pass_rate:.0%}"
        )
    if policy.min_case_pass_rate is not None:
        reasons.extend(
            f"{case.case_id}: passes {case.pass_rate:.0%} of its attempts, below the minimum of "
            f"{policy.min_case_pass_rate:.0%}"
            for case in result.cases
            if case.runs and case.pass_rate < policy.min_case_pass_rate
        )

    measured = baseline is not None and baseline.runs > 0
    if not measured and policy.min_pass_rate is None and policy.min_case_pass_rate is None:
        # Attempts that could not be run have a rule of their own.
        failed = sum(
            1
            for case in result.cases
            for attempt in case.attempts
            if attempt.passed is False and attempt.status != "error"
        )
        if failed:
            reasons.append(
                f"{failed} of {result.runs} attempts failed, and without a baseline or a minimum pass rate "
                "every attempt has to pass"
            )

    comparison: Comparison | None = None
    if baseline is not None:
        comparison = compare(
            result, baseline, alpha=policy.alpha, min_drop=policy.min_drop, correction=policy.correction
        )
        for fallen in comparison.regressed:
            counts = f"from {fallen.baseline_passes}/{fallen.baseline_runs} to {fallen.passes}/{fallen.runs}"
            if fallen.tested:
                reasons.append(f"{fallen.case_id}: regressed {counts} (p = {fallen.adjusted_p:.3f})")
            else:
                reasons.append(
                    f"{fallen.case_id}: fell {counts}, and with so few attempts the pass rates "
                    "are compared as they are"
                )
        if comparison.suite_regressed and not comparison.regressed:
            reasons.append(
                f"the suite as a whole regressed from {baseline.pass_rate:.0%} to {result.pass_rate:.0%} "
                f"(p = {comparison.suite_p_value:.3f})"
            )
        if policy.fail_on_missing:
            reasons.extend(
                f"{case.case_id}: is in the baseline and was not run" for case in comparison.of("missing")
            )
        if policy.max_cost_increase is not None:
            # The cases that are in both, or a change of the suite would look like a change in cost.
            both = [
                (baseline.cases[case.case_id].mean_cost_usd, case.mean_cost_usd)
                for case in result.cases
                if case.attempts and case.case_id in baseline.cases and baseline.cases[case.case_id].runs
            ]
            before_cost = sum(then for then, _ in both) / len(both) if both else 0.0
            after_cost = sum(now for _, now in both) / len(both) if both else 0.0
            if before_cost > 0 and after_cost > before_cost * (1 + policy.max_cost_increase):
                reasons.append(
                    f"the average cost of an attempt rose from ${before_cost:.4f} to ${after_cost:.4f}, "
                    f"more than the allowed {policy.max_cost_increase:.0%}"
                )
    return GateResult(passed=not reasons, reasons=reasons, comparison=comparison)
