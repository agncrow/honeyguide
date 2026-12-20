"""Honeyguide evals: measure what an agent does, and stop a change that makes it worse.

A :class:`Suite` holds :class:`EvalCase` objects: an input and the checks that say what a
good run looks like, on the answer and on the way there. :func:`run_suite` runs every case
several times against a :class:`Target` (a workflow, one model, or any function) and
returns pass rates with confidence intervals. :func:`gate` compares them with a
:class:`Baseline` and says whether the change may go on.

Checks that need no model live in :mod:`honeyguide.evals.checks`. :class:`LLMJudge` asks
a model, and :func:`human` asks a person. A recorded run becomes a case with
:func:`case_from_trace`. :mod:`honeyguide.evals.adversarial` plants attacks, and
:func:`record_quality` hands the measured pass rates to model routing.
:func:`render_report`, :func:`render_trace` and :func:`render_diff` make pages to look at:
the result of a suite, one run, and two runs side by side. :class:`LiveEvals` scores a
sample of the runs that end in production with the same checks, and :func:`live_summary`
shows how they did.
"""

from __future__ import annotations

from . import adversarial, checks
from .baseline import (
    Baseline,
    BaselineCase,
    CaseComparison,
    Comparison,
    GatePolicy,
    GateResult,
    compare,
    gate,
    promote,
)
from .case import EvalCase, Suite, load_suite, save_suite
from .feedback import QualityObservation, compare_models, observations, record_quality
from .judge import Calibration, Disagreement, JudgeVerdict, LLMJudge, calibrate
from .live import LIVE_SKIP_TAG, CheckRate, LiveEvals, LiveGroup, LiveScore, LiveSummary, live_summary
from .outcome import ModelUse, Outcome, Step, Usage
from .review import (
    EVALS_MIGRATIONS,
    DbReviewQueue,
    InMemoryReviewQueue,
    Review,
    ReviewQueue,
    apply_reviews,
    human,
    labelled,
)
from .runner import AttemptResult, CaseResult, SuiteResult, run_suite
from .scoring import (
    FunctionScorer,
    Score,
    Scorer,
    Verdict,
    check,
    grade,
    make_scorer,
    register,
    registered,
)
from .targets import CallableTarget, EvalEnv, ModelTarget, Target, WorkflowTarget, as_target
from .tracecase import add_trace, case_from_trace, suite_from_traces
from .viewer import diff_summary, render_diff, render_report, render_trace, trace_summary

__version__ = "0.2.0"

__all__ = [
    "EVALS_MIGRATIONS",
    "LIVE_SKIP_TAG",
    "AttemptResult",
    "Baseline",
    "BaselineCase",
    "Calibration",
    "CallableTarget",
    "CaseComparison",
    "CaseResult",
    "CheckRate",
    "Comparison",
    "DbReviewQueue",
    "Disagreement",
    "EvalCase",
    "EvalEnv",
    "FunctionScorer",
    "GatePolicy",
    "GateResult",
    "InMemoryReviewQueue",
    "JudgeVerdict",
    "LLMJudge",
    "LiveEvals",
    "LiveGroup",
    "LiveScore",
    "LiveSummary",
    "ModelTarget",
    "ModelUse",
    "Outcome",
    "QualityObservation",
    "Review",
    "ReviewQueue",
    "Score",
    "Scorer",
    "Step",
    "Suite",
    "SuiteResult",
    "Target",
    "Usage",
    "Verdict",
    "WorkflowTarget",
    "add_trace",
    "adversarial",
    "apply_reviews",
    "as_target",
    "calibrate",
    "case_from_trace",
    "check",
    "checks",
    "compare",
    "compare_models",
    "diff_summary",
    "gate",
    "grade",
    "human",
    "labelled",
    "live_summary",
    "load_suite",
    "make_scorer",
    "observations",
    "promote",
    "record_quality",
    "register",
    "registered",
    "render_diff",
    "render_report",
    "render_trace",
    "run_suite",
    "save_suite",
    "suite_from_traces",
    "trace_summary",
]
