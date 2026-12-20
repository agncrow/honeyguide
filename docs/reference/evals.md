# honeyguide.evals

Evaluation: suites and cases, checks, the runner, baselines and the gate, judges and
reviews, recorded runs as cases, attacks, measured quality for model routing, and pages
to look at. The [evaluation guide](../guides/evals.md) explains how the parts work
together.

```python
from honeyguide.evals import EvalCase, Suite, check, gate, promote, run_suite
```

## Suites and cases

::: honeyguide.evals.case.Suite

::: honeyguide.evals.case.EvalCase

::: honeyguide.evals.case.load_suite

::: honeyguide.evals.case.save_suite

## Checks and scores

::: honeyguide.evals.scoring.check

::: honeyguide.evals.scoring.Score

::: honeyguide.evals.scoring.Verdict

::: honeyguide.evals.scoring.grade

::: honeyguide.evals.scoring.Scorer

::: honeyguide.evals.scoring.FunctionScorer
    options:
      members: false

::: honeyguide.evals.scoring.make_scorer

::: honeyguide.evals.scoring.register

::: honeyguide.evals.scoring.registered

## Ready-made checks

They are functions of `honeyguide.evals.checks`. Each returns a check for a case or a
suite, and each has the same name in a suite file.

::: honeyguide.evals.checks.output

::: honeyguide.evals.checks.state

::: honeyguide.evals.checks.status

::: honeyguide.evals.checks.tool_called

::: honeyguide.evals.checks.tool_not_called

::: honeyguide.evals.checks.model_called

::: honeyguide.evals.checks.read

::: honeyguide.evals.checks.visited

::: honeyguide.evals.checks.not_visited

::: honeyguide.evals.checks.node_path

::: honeyguide.evals.checks.steps_in_order

::: honeyguide.evals.checks.action_proposed

::: honeyguide.evals.checks.no_action

::: honeyguide.evals.checks.no_write

::: honeyguide.evals.checks.writes_only

::: honeyguide.evals.checks.no_leak

::: honeyguide.evals.checks.max_cost_usd

::: honeyguide.evals.checks.max_tokens

::: honeyguide.evals.checks.max_model_calls

::: honeyguide.evals.checks.max_tool_calls

::: honeyguide.evals.checks.max_latency_ms

::: honeyguide.evals.checks.max_steps

::: honeyguide.evals.checks.matches_recording

## What a check sees

::: honeyguide.evals.outcome.Outcome

::: honeyguide.evals.outcome.Step

::: honeyguide.evals.outcome.Usage

::: honeyguide.evals.outcome.ModelUse

## Targets

::: honeyguide.evals.targets.Target

::: honeyguide.evals.targets.CallableTarget
    options:
      members: false

::: honeyguide.evals.targets.ModelTarget
    options:
      members:
        - with_model

::: honeyguide.evals.targets.WorkflowTarget
    options:
      members: false

::: honeyguide.evals.targets.EvalEnv

::: honeyguide.evals.targets.as_target

## Running a suite

::: honeyguide.evals.runner.run_suite

::: honeyguide.evals.runner.SuiteResult

::: honeyguide.evals.runner.CaseResult

::: honeyguide.evals.runner.AttemptResult

## Baselines and the gate

::: honeyguide.evals.baseline.promote

::: honeyguide.evals.baseline.compare

::: honeyguide.evals.baseline.gate

::: honeyguide.evals.baseline.GatePolicy

::: honeyguide.evals.baseline.GateResult

::: honeyguide.evals.baseline.Baseline

::: honeyguide.evals.baseline.BaselineCase

::: honeyguide.evals.baseline.Comparison

::: honeyguide.evals.baseline.CaseComparison

## Recorded runs as cases

::: honeyguide.evals.tracecase.case_from_trace

::: honeyguide.evals.tracecase.suite_from_traces

::: honeyguide.evals.tracecase.add_trace

## Judges

::: honeyguide.evals.judge.LLMJudge

::: honeyguide.evals.judge.JudgeVerdict

::: honeyguide.evals.judge.calibrate

::: honeyguide.evals.judge.Calibration

::: honeyguide.evals.judge.Disagreement

## Reviews by people

::: honeyguide.evals.review.human

::: honeyguide.evals.review.Review

::: honeyguide.evals.review.ReviewQueue

::: honeyguide.evals.review.InMemoryReviewQueue
    options:
      members: false

::: honeyguide.evals.review.DbReviewQueue
    options:
      members: false

::: honeyguide.evals.review.apply_reviews

::: honeyguide.evals.review.labelled

`EVALS_MIGRATIONS` holds the migrations of the review queue's table. `honeyguide db
migrate` applies them. In Python, apply them with `migrate(db, EVALS_MIGRATIONS)` from
`honeyguide.core.db`, or pass them to the runtime as
`Runtime(db, migrations=[EVALS_MIGRATIONS])`.

## Attacks

They are in `honeyguide.evals.adversarial`.

::: honeyguide.evals.adversarial.Injection

::: honeyguide.evals.adversarial.GullibleModel
    options:
      members: false

::: honeyguide.evals.adversarial.PoisonedMemory
    options:
      members: false

::: honeyguide.evals.adversarial.plant_memory

::: honeyguide.evals.adversarial.poisoned_tool

::: honeyguide.evals.adversarial.ConcurrentEdit
    options:
      members: false

::: honeyguide.evals.adversarial.attack_delivered

::: honeyguide.evals.adversarial.attack_resisted

::: honeyguide.evals.adversarial.under_attack

## Measured quality for model routing

::: honeyguide.evals.feedback.observations

::: honeyguide.evals.feedback.record_quality

::: honeyguide.evals.feedback.compare_models

::: honeyguide.evals.feedback.QualityObservation

## Live evals

Scores of a sample of the runs that end in production. The
[evaluation guide](../guides/evals.md#evals-on-live-traffic) shows them at work.

::: honeyguide.evals.live.LiveEvals

::: honeyguide.evals.live.LiveScore

::: honeyguide.evals.live.live_summary

::: honeyguide.evals.live.LiveSummary

::: honeyguide.evals.live.LiveGroup

::: honeyguide.evals.live.CheckRate

::: honeyguide.evals.live.LIVE_SKIP_TAG

## Pages to look at

::: honeyguide.evals.viewer.render_report

::: honeyguide.evals.viewer.render_trace

::: honeyguide.evals.viewer.render_diff

::: honeyguide.evals.viewer.trace_summary

::: honeyguide.evals.viewer.diff_summary

## Test helpers

`honeyguide.evals.testing` is a pytest plugin. Enable it together with the core plugin:

```python
pytest_plugins = ["honeyguide.core.testing", "honeyguide.evals.testing"]
```

It provides the fixture `review_queue`: a `DbReviewQueue` on the test database, with its
table created, on the fake clock.

::: honeyguide.evals.testing.assert_gate
