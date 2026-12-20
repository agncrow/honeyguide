"""``honeyguide eval``: run suites, gate on the result, look at it, and review by hand."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from pathlib import Path
from typing import Any, ParamSpec, TypeVar

import click

from honeyguide.core import DbQualityStore
from honeyguide.core.clock import FakeClock
from honeyguide.core.quality import ANY_TENANT
from honeyguide.evals import (
    AttemptResult,
    Baseline,
    Comparison,
    DbReviewQueue,
    EvalCase,
    GatePolicy,
    GateResult,
    LiveSummary,
    Review,
    SuiteResult,
    add_trace,
    apply_reviews,
    compare,
    gate,
    live_summary,
    load_suite,
    promote,
    record_quality,
    render_report,
    run_suite,
)

from .common import (
    DATABASE_VARIABLE,
    CliError,
    database_options,
    duration,
    handled,
    load_object,
    open_database,
    say,
    say_json,
    table,
    use_working_folder,
    when,
    write_file,
)

P = ParamSpec("P")
R = TypeVar("R")

_FILE = click.Path(dir_okay=False, path_type=Path)
_EXISTING = click.Path(exists=True, dir_okay=False, path_type=Path)


@click.group("eval")
def eval_group() -> None:
    """Run eval suites, gate on the result, and look at it."""


# -- the gate's rules, shared by the commands that apply them ------------------------------------


def policy_options(command: Callable[P, R]) -> Callable[P, R]:
    """The options that make a :class:`GatePolicy`."""
    options: list[Callable[[Any], Any]] = [
        click.option(
            "--alpha",
            type=click.FloatRange(min=0, max=1, min_open=True),
            default=0.05,
            show_default=True,
            help="The significance level for a regression against the baseline.",
        ),
        click.option(
            "--min-drop",
            type=click.FloatRange(min=0, max=1),
            default=0.0,
            show_default=True,
            help="How far a pass rate has to fall before the fall can count, as a share: 0.1 is ten points.",
        ),
        click.option(
            "--correction",
            type=click.Choice(["holm", "none"]),
            default="holm",
            show_default=True,
            help="How the number of cases is accounted for when each is tested.",
        ),
        click.option(
            "--min-pass-rate",
            type=click.FloatRange(min=0, max=1),
            help="The share of attempts the suite as a whole must pass, such as 0.9.",
        ),
        click.option(
            "--min-case-pass-rate",
            type=click.FloatRange(min=0, max=1),
            help="The share of its attempts every single case must pass.",
        ),
        click.option(
            "--max-cost-increase",
            type=click.FloatRange(min=0),
            help="Refuse a result whose cost per attempt rose by more than this share of the baseline's.",
        ),
        click.option(
            "--allow-hard-failures", is_flag=True, help="Do not refuse a result for a failed hard check."
        ),
        click.option(
            "--allow-errors", is_flag=True, help="Do not refuse a result for attempts that could not run."
        ),
        click.option(
            "--allow-missing", is_flag=True, help="Do not refuse a result that lacks a baseline case."
        ),
    ]
    for option in reversed(options):
        command = option(command)
    return command


def _policy(settings: dict[str, Any]) -> GatePolicy:
    return GatePolicy(
        alpha=settings.pop("alpha"),
        min_drop=settings.pop("min_drop"),
        correction=settings.pop("correction"),
        min_pass_rate=settings.pop("min_pass_rate"),
        min_case_pass_rate=settings.pop("min_case_pass_rate"),
        max_cost_increase=settings.pop("max_cost_increase"),
        fail_on_hard=not settings.pop("allow_hard_failures"),
        fail_on_error=not settings.pop("allow_errors"),
        fail_on_missing=not settings.pop("allow_missing"),
    )


# -- output --------------------------------------------------------------------------------------


def _say_comparison(comparison: Comparison, source: Path) -> None:
    say(f"against the baseline {source}:")
    width = max([len(case.case_id) for case in comparison.cases] + [4])
    for case in comparison.cases:
        if case.verdict == "new":
            say(f"  {case.case_id:<{width}}  new case         {case.passes}/{case.runs}")
        elif case.verdict == "missing":
            say(
                f"  {case.case_id:<{width}}  not run          was {case.baseline_passes}/{case.baseline_runs}"
            )
        else:
            p_value = "p < 0.001" if case.adjusted_p < 0.001 else f"p = {case.adjusted_p:.3f}"
            if not case.tested:
                p_value = "too few attempts to test"
            say(
                f"  {case.case_id:<{width}}  {case.verdict:<9}  from {case.baseline_passes}/{case.baseline_runs} "
                f"to {case.passes}/{case.runs}  ({p_value})"
            )


def _say_gate(verdict: GateResult) -> None:
    say("gate: passed" if verdict.passed else "gate: failed")
    for reason in verdict.reasons:
        say(f"  - {reason}")


def _judge(
    result: SuiteResult, baseline_file: Path | None, apply_gate: bool, policy: GatePolicy
) -> tuple[GateResult | None, Comparison | None]:
    """Set a result against the baseline, and apply the gate when it was asked for."""
    baseline = Baseline.load(baseline_file) if baseline_file is not None else None
    if apply_gate:
        verdict = gate(result, baseline, policy)
        if verdict.comparison is not None and baseline_file is not None:
            _say_comparison(verdict.comparison, baseline_file)
        _say_gate(verdict)
        return verdict, verdict.comparison
    if baseline is not None and baseline_file is not None:
        comparison = compare(
            result, baseline, alpha=policy.alpha, min_drop=policy.min_drop, correction=policy.correction
        )
        _say_comparison(comparison, baseline_file)
        return None, comparison
    return None, None


def _metadata(pairs: tuple[str, ...]) -> dict[str, str]:
    metadata: dict[str, str] = {}
    for pair in pairs:
        key, separator, value = pair.partition("=")
        if not separator or not key:
            raise CliError(f"--meta takes KEY=VALUE, got {pair!r}")
        metadata[key] = value
    return metadata


# -- run -----------------------------------------------------------------------------------------


@eval_group.command("run")
@click.argument("suite", metavar="SUITE")
@click.option(
    "--target", "-t", metavar="MODULE:ATTRIBUTE", help="What to run. Defaults to the suite's target."
)
@click.option("--runs", "-n", type=click.IntRange(min=1), help="How often each case is attempted.")
@click.option("--case", "cases", multiple=True, metavar="ID", help="Run only this case. May be given again.")
@click.option("--tag", "tags", multiple=True, help="Run only the cases with this tag. May be given again.")
@click.option(
    "--concurrency",
    type=click.IntRange(min=1),
    default=4,
    show_default=True,
    help="How many attempts run at the same time.",
)
@click.option(
    "--clock",
    type=click.Choice(["system", "simulated"]),
    default="system",
    show_default=True,
    help="With 'simulated' every attempt runs on a clock of its own that only moves when the run waits.",
)
@click.option("--judge", metavar="MODULE:ATTRIBUTE", help="The model gateway that LLM judges ask.")
@database_options
@click.option("--out", "-o", type=_FILE, help="Write the result to this JSON file.")
@click.option("--report", type=_FILE, help="Write the report to this HTML file.")
@click.option("--traces", type=click.Path(file_okay=False, path_type=Path), help="A folder for traces.")
@click.option(
    "--save-traces",
    type=click.Choice(["failed", "all", "none"]),
    default="failed",
    show_default=True,
    help="Which attempts leave a trace in the folder.",
)
@click.option(
    "--meta", multiple=True, metavar="KEY=VALUE", help="Keep a note with the result, such as a commit."
)
@click.option("--baseline", type=_EXISTING, help="Compare the result with this baseline.")
@click.option(
    "--gate", "apply_gate", is_flag=True, help="End with exit code 1 when the gate refuses the result."
)
@policy_options
@click.option("--quiet", "-q", is_flag=True, help="Do not show progress.")
@handled
def run_command(
    suite: str,
    target: str | None,
    runs: int | None,
    cases: tuple[str, ...],
    tags: tuple[str, ...],
    concurrency: int,
    clock: str,
    judge: str | None,
    db_url: str | None,
    db_schema: str | None,
    out: Path | None,
    report: Path | None,
    traces: Path | None,
    save_traces: str,
    meta: tuple[str, ...],
    baseline: Path | None,
    apply_gate: bool,
    quiet: bool,
    **rules: Any,
) -> None:
    """Run the cases of SUITE and report the pass rates.

    SUITE is a .yaml, .yml or .json file, or MODULE:ATTRIBUTE for a suite written in
    Python. The folder the command is run in is importable.

    The command ends with exit code 0 when the suite ran, whatever its pass rates. With
    --gate it ends with 1 when the gate refuses the result. A mistake in the suite or in
    an option ends it with 2.

    The database is only needed for checks that ask a person: their questions go on the
    review queue in it.
    """
    use_working_folder()
    policy = _policy(rules)
    loaded = load_suite(suite)
    reference = target or loaded.target
    if not reference:
        raise CliError(f"suite {loaded.name} names no target: give --target MODULE:ATTRIBUTE")
    asks_a_person = any(scorer.name == "human" for case in loaded.cases for scorer in loaded.checks_for(case))
    if asks_a_person and not db_url:
        raise CliError(
            f"suite {loaded.name} has checks that ask a person, and their questions go on the review queue "
            f"in the database: give --db or set {DATABASE_VARIABLE}"
        )
    subject = load_object(reference, what="the target")
    gateway = load_object(judge, what="the judge") if judge else None
    metadata = _metadata(meta)

    def progress(case: EvalCase, attempt: AttemptResult) -> None:
        if attempt.passed is None:
            mark = "?"
        elif attempt.passed:
            mark = "."
        else:
            mark = "E" if attempt.status == "error" else "F"
        click.echo(mark, nl=False, err=True)

    async def main() -> SuiteResult:
        settings: dict[str, Any] = {
            "runs": runs,
            "concurrency": concurrency,
            "clock": FakeClock if clock == "simulated" else None,
            "judge": gateway,
            "traces_dir": traces,
            "save_traces": save_traces,
            "on_attempt": None if quiet else progress,
            "metadata": metadata,
            "cases": list(cases) or None,
            "tags": list(tags) or None,
        }
        if db_url:
            async with open_database(db_url, db_schema) as database:
                return await run_suite(loaded, subject, review_queue=DbReviewQueue(database), **settings)
        return await run_suite(loaded, subject, **settings)

    try:
        result = asyncio.run(main())
    finally:
        if not quiet:
            click.echo("", err=True)

    say(result.summary())
    if out is not None:
        write_file(out, result.to_json() + "\n")
        say(f"wrote {out}")
    verdict, comparison = _judge(result, baseline, apply_gate, policy)
    if report is not None:
        write_file(report, render_report(result, gate=verdict, comparison=comparison))
        say(f"wrote {report}")
    if verdict is not None and not verdict.passed:
        raise click.exceptions.Exit(1)


# -- a saved result ------------------------------------------------------------------------------


@eval_group.command("gate")
@click.argument("result_file", metavar="RESULT", type=_EXISTING)
@click.option("--baseline", type=_EXISTING, help="Compare the result with this baseline.")
@click.option("--report", type=_FILE, help="Write the report to this HTML file.")
@policy_options
@handled
def gate_command(result_file: Path, baseline: Path | None, report: Path | None, **rules: Any) -> None:
    """Decide whether the saved RESULT may go on.

    Ends with exit code 0 when the gate passes and with 1 when it refuses the result.
    Without --baseline only the absolute rules apply: hard checks, attempts that could
    not run and the minimum pass rates.
    """
    result = SuiteResult.load(result_file)
    verdict, comparison = _judge(result, baseline, True, _policy(rules))
    if report is not None:
        write_file(report, render_report(result, gate=verdict, comparison=comparison))
        say(f"wrote {report}")
    if verdict is not None and not verdict.passed:
        raise click.exceptions.Exit(1)


@eval_group.command("report")
@click.argument("result_file", metavar="RESULT", type=_EXISTING)
@click.option("--out", "-o", type=_FILE, required=True, help="The HTML file to write.")
@click.option("--baseline", type=_EXISTING, help="Set every case against this baseline.")
@click.option("--gate", "apply_gate", is_flag=True, help="Show the gate's decision on the page.")
@click.option("--title", help="The heading of the page.")
@policy_options
@handled
def report_command(
    result_file: Path, out: Path, baseline: Path | None, apply_gate: bool, title: str | None, **rules: Any
) -> None:
    """Write the saved RESULT as a page to look at.

    The page stands alone: it loads nothing and runs no script, so it can be attached to
    a CI job or mailed. The command ends with exit code 0 whatever the result says.
    """
    result = SuiteResult.load(result_file)
    verdict, comparison = _judge(result, baseline, apply_gate, _policy(rules))
    write_file(out, render_report(result, gate=verdict, comparison=comparison, title=title))
    say(f"wrote {out}")


@eval_group.command("promote")
@click.argument("result_file", metavar="RESULT", type=_EXISTING)
@click.option("--out", "-o", type=_FILE, required=True, help="The baseline file to write.")
@handled
def promote_command(result_file: Path, out: Path) -> None:
    """Make the saved RESULT the baseline that later runs are compared with.

    The baseline is a small JSON file that belongs in the repository. A result with
    attempts that could not be run is refused.
    """
    result = SuiteResult.load(result_file)
    baseline = promote(result)
    write_file(out, baseline.model_dump_json(indent=2) + "\n")
    say(f"wrote {out}: {baseline.passes} of {baseline.runs} attempts passed in {len(baseline.cases)} cases")


# -- what routing learns from a result -----------------------------------------------------------


@eval_group.command("record")
@click.argument("result_file", metavar="RESULT", type=_EXISTING)
@database_options
@click.option("--tenant", help="Record for this tenant only. For every tenant by default.")
@click.option(
    "--task-type", "task_types", multiple=True, help="Record only this task type. May be given again."
)
@handled
def record_command(
    result_file: Path,
    db_url: str | None,
    db_schema: str | None,
    tenant: str | None,
    task_types: tuple[str, ...],
) -> None:
    """Tell the model router how the models did in the saved RESULT.

    The pass counts of every model on every task type are added to the quality store in
    the database. A router with a quality store prefers the cheapest model whose measured
    pass rate meets the task's minimum. Record a result once: the counts add up.
    """
    result = SuiteResult.load(result_file)

    async def main() -> list[Any]:
        async with open_database(db_url, db_schema) as database:
            return await record_quality(
                result,
                DbQualityStore(database),
                tenant_id=tenant or ANY_TENANT,
                task_types=list(task_types) or None,
            )

    recorded = asyncio.run(main())
    if not recorded:
        say("the result has no attempts with a verdict and a model call: nothing was recorded")
        return
    rows = [(entry.task_type, entry.model, f"{entry.passes}/{entry.runs}") for entry in recorded]
    say(table(rows, ("task type", "model", "passed")))
    say(f"recorded for {'tenant ' + tenant if tenant else 'every tenant'}")


@eval_group.command("quality")
@click.argument("task_type")
@database_options
@click.option("--tenant", help="Add this tenant's own measurements to the shared ones.")
@handled
def quality_command(task_type: str, db_url: str | None, db_schema: str | None, tenant: str | None) -> None:
    """Show what the model router knows about the models on TASK_TYPE."""

    async def main() -> dict[str, Any]:
        async with open_database(db_url, db_schema) as database:
            return dict(await DbQualityStore(database).scores(task_type, tenant_id=tenant))

    scores = asyncio.run(main())
    if not scores:
        say(f"nothing is recorded for {task_type}")
        return
    rows = [
        (
            score.model,
            f"{score.passes}/{score.runs}",
            f"{score.pass_rate:.0%}",
            f"{score.lower_bound:.2f}",
            f"${score.mean_cost_usd:.4f}",
            f"{score.mean_latency_ms:.0f} ms",
        )
        for score in sorted(scores.values(), key=lambda item: item.model)
    ]
    say(table(rows, ("model", "passed", "rate", "at least", "mean cost", "mean time")))


# -- suites --------------------------------------------------------------------------------------


@eval_group.command("cases")
@click.argument("suite", metavar="SUITE")
@click.option("--tag", "tags", multiple=True, help="List only the cases with this tag. May be given again.")
@handled
def cases_command(suite: str, tags: tuple[str, ...]) -> None:
    """List the cases of SUITE with their checks. Reading the file also checks it."""
    use_working_folder()
    loaded = load_suite(suite)
    chosen = loaded.select(tags=list(tags)) if tags else loaded
    target = f", target {loaded.target}" if loaded.target else ""
    cases = "1 case" if len(chosen.cases) == 1 else f"{len(chosen.cases)} cases"
    runs = "1 run" if loaded.runs == 1 else f"{loaded.runs} runs"
    say(f"suite {loaded.name}: {cases}, {runs} each{target}")
    for case in chosen.cases:
        checks = ", ".join(scorer.name for scorer in loaded.checks_for(case)) or "completes"
        notes = []
        if case.runs is not None:
            notes.append(f"{case.runs} runs")
        if case.trace is not None:
            notes.append(f"recorded run, replay {case.replay}")
        if case.tags:
            notes.append("tags " + ", ".join(case.tags))
        suffix = f"  ({'; '.join(notes)})" if notes else ""
        say(f"  {case.id}: {checks}{suffix}")


@eval_group.command("add-trace")
@click.argument("suite_file", metavar="SUITE", type=_FILE)
@click.argument("trace_file", metavar="TRACE", type=_EXISTING)
@click.option("--id", "case_id", help="The id of the new case. The run's id by default.")
@click.option("--description", default="", help="What the case is about.")
@click.option(
    "--replay",
    type=click.Choice(["recorded", "evidence", "live"]),
    default="recorded",
    show_default=True,
    help="How the recording is used when the case runs.",
)
@click.option("--tag", "tags", multiple=True, help="A tag for the case. May be given again.")
@handled
def add_trace_command(
    suite_file: Path,
    trace_file: Path,
    case_id: str | None,
    description: str,
    replay: str,
    tags: tuple[str, ...],
) -> None:
    """Add the recorded run in TRACE to the suite file SUITE as a new case.

    The suite file is created when it does not exist. The trace is copied to the traces
    folder next to it. The new case passes when a run comes out like the recorded one.

    A trace holds what the run read and wrote. Mask what must not be in a repository
    before the trace goes into one.
    """
    use_working_folder()
    case = add_trace(
        suite_file,
        trace_file,
        id=case_id,
        description=description,
        replay=replay,
        tags=tags,
    )
    say(f"added case {case.id} to {suite_file}")


# -- live evals ----------------------------------------------------------------------------------


def _percent(value: float | None) -> str:
    return "-" if value is None else f"{value * 100:.1f}%"


async def _has_live_scores(database: Any) -> bool:
    try:
        await database.fetch_val("SELECT COUNT(*) FROM hg_eval_live_scores WHERE 1 = 0")
    except Exception:
        return False
    return True


@eval_group.command("live")
@click.option("--name", "evaluator", help="Only the scores of the live evals of this name.")
@click.option("--workflow", help="Only runs of this workflow.")
@click.option("--tenant", help="Only runs of this tenant.")
@click.option(
    "--since",
    metavar="DURATION",
    callback=duration,
    default="7d",
    show_default=True,
    help="Count the runs that ended in this last stretch of time, such as 24h or 30d (units: s, m, h, d, w).",
)
@click.option(
    "--failures",
    type=click.IntRange(min=0),
    default=5,
    show_default=True,
    help="How many of the runs that failed to list for each workflow version.",
)
@click.option("--json", "as_json", is_flag=True, help="Print the summary as JSON.")
@database_options
@handled
def live_command(
    evaluator: str | None,
    workflow: str | None,
    tenant: str | None,
    since: float,
    failures: int,
    as_json: bool,
    db_url: str | None,
    db_schema: str | None,
) -> None:
    """Show how the runs that live evals scored did, by workflow version and by check."""

    async def main() -> LiveSummary:
        async with open_database(db_url, db_schema) as database:
            if not await _has_live_scores(database):
                raise CliError("this database has no live eval scores yet: run `honeyguide db migrate` first")
            return await live_summary(
                database,
                since=since,
                evaluator=evaluator,
                workflow=workflow,
                tenant=tenant,
                failures=failures,
            )

    summary = asyncio.run(main())
    if as_json:
        say_json(summary.model_dump(mode="json"))
        return
    if not summary.groups:
        say(f"no runs that ended since {when(summary.since)} UTC were scored by live evals")
        return
    for index, group in enumerate(summary.groups):
        if index:
            say()
        say(f"{group.evaluator}: workflow {group.workflow}, version {group.workflow_version}")
        counts = f"  {group.runs} runs scored: {group.passed} passed, {group.failed} failed"
        if group.pending:
            counts += f", {group.pending} wait for a person"
        say(counts)
        if group.passed + group.failed:
            low, high = group.interval
            say(f"  pass rate {_percent(group.pass_rate)} (95% interval {_percent(low)} to {_percent(high)})")
        rows = [
            (check.name, f"{check.passed}/{check.runs}", _percent(check.pass_rate)) for check in group.checks
        ]
        for line in table(rows, ["check", "passed", "rate"]).splitlines():
            say(f"  {line}")
        if group.failures:
            say("  latest failures: " + ", ".join(group.failures))
        say(f"  runs that ended from {when(group.first_ended_at)} to {when(group.last_ended_at)} UTC")


# -- reviews by a person -------------------------------------------------------------------------


@eval_group.group("reviews")
def reviews_group() -> None:
    """Answer the questions that checks put to a person."""


def _one_line(value: Any, limit: int = 70) -> str:
    text = (
        value if isinstance(value, str) else json.dumps(value, ensure_ascii=True, sort_keys=True, default=str)
    )
    text = " ".join(text.split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _say_review(review: Review) -> None:
    say(f"review {review.review_id}")
    say(f"  suite {review.suite}, case {review.case_id}, attempt {review.attempt}, check {review.check}")
    say(f"  question: {review.question}")
    say("  input:")
    say(_indented(review.input))
    say("  answer:")
    say(_indented(review.output))
    if review.status == "decided":
        decision = "passed" if review.passed else "failed"
        reason = f": {review.reason}" if review.reason else ""
        say(f"  decided by {review.reviewer}: {decision}{reason}")
    else:
        say("  not decided yet")


def _indented(value: Any) -> str:
    text = (
        value
        if isinstance(value, str)
        else json.dumps(value, indent=2, ensure_ascii=True, sort_keys=True, default=str)
    )
    return "\n".join(f"    {line}" for line in text.splitlines()) or "    (nothing)"


@reviews_group.command("list")
@click.option("--suite", help="Only the reviews of this suite.")
@click.option("--decided", is_flag=True, help="List the reviews that were decided, not the open ones.")
@click.option("--limit", type=click.IntRange(min=1), default=100, show_default=True)
@database_options
@handled
def reviews_list_command(
    suite: str | None, decided: bool, limit: int, db_url: str | None, db_schema: str | None
) -> None:
    """List the reviews that wait for a person, oldest first."""

    async def main() -> list[Review]:
        async with open_database(db_url, db_schema) as database:
            queue = DbReviewQueue(database)
            if decided:
                return await queue.decided(suite=suite, limit=limit)
            return await queue.pending(suite=suite, limit=limit)

    reviews = asyncio.run(main())
    if not reviews:
        say("no reviews were decided" if decided else "no reviews wait for a person")
        return
    for review in reviews:
        state = ""
        if review.status == "decided":
            state = f"  {'passed' if review.passed else 'failed'} by {review.reviewer}"
        say(f"{review.review_id}  {review.suite}/{review.case_id}#{review.attempt}  {review.check}{state}")
        say(f"    {_one_line(review.question)}")


@reviews_group.command("show")
@click.argument("review_id", metavar="REVIEW")
@database_options
@handled
def reviews_show_command(review_id: str, db_url: str | None, db_schema: str | None) -> None:
    """Show the question of REVIEW with the input and the answer under review."""

    async def main() -> Review:
        async with open_database(db_url, db_schema) as database:
            return await DbReviewQueue(database).get(review_id)

    _say_review(asyncio.run(main()))


@reviews_group.command("decide")
@click.argument("review_id", metavar="REVIEW")
@click.option("--pass/--fail", "passed", default=None, help="The decision.")
@click.option("--by", "reviewer", required=True, help="Who decides.")
@click.option("--reason", default="", help="A comment, shown in the report next to the check.")
@click.option(
    "--value", type=click.FloatRange(min=0, max=1), help="A grade between 0 and 1, for a graded check."
)
@database_options
@handled
def reviews_decide_command(
    review_id: str,
    passed: bool | None,
    reviewer: str,
    reason: str,
    value: float | None,
    db_url: str | None,
    db_schema: str | None,
) -> None:
    """Record a person's decision on REVIEW. A review can be decided once."""
    if passed is None:
        raise CliError("say what the decision is: --pass or --fail")
    decision: bool = passed

    async def main() -> Review:
        async with open_database(db_url, db_schema) as database:
            return await DbReviewQueue(database).decide(
                review_id, passed=decision, reviewer=reviewer, reason=reason, value=value
            )

    review = asyncio.run(main())
    say(f"review {review.review_id}: {'passed' if review.passed else 'failed'}, decided by {review.reviewer}")


@eval_group.command("apply-reviews")
@click.argument("result_file", metavar="RESULT", type=_EXISTING)
@click.option("--out", "-o", type=_FILE, help="Where to write the updated result. RESULT itself by default.")
@database_options
@handled
def apply_reviews_command(
    result_file: Path, out: Path | None, db_url: str | None, db_schema: str | None
) -> None:
    """Bring the decisions made since into the saved RESULT.

    Every attempt whose review was decided gets its verdict. Attempts whose reviews are
    still open stay undecided.
    """
    result = SuiteResult.load(result_file)

    async def main() -> SuiteResult:
        async with open_database(db_url, db_schema) as database:
            return await apply_reviews(result, DbReviewQueue(database))

    updated = asyncio.run(main())
    decided = result.pending - updated.pending
    target = out or result_file
    write_file(target, updated.to_json() + "\n")
    still = "1 still waits" if updated.pending == 1 else f"{updated.pending} still wait"
    say(f"{decided} of {result.pending} waiting attempts were decided, {still}")
    say(updated.summary())
    say(f"wrote {target}")
