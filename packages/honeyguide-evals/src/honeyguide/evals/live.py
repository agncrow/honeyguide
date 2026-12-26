"""Evals on live traffic: score a sample of the runs that end in production with the
checks of your eval suites, and see how they do over time.

::

    from honeyguide.evals import LiveEvals, LLMJudge, checks
    from honeyguide.server import WebhookDispatcher

    live = LiveEvals(
        "support-quality",
        workflows=["support"],
        checks=[
            checks.status("completed"),
            checks.max_cost_usd(0.05),
            LLMJudge("The reply answers the question."),
        ],
        sample=0.05,
        judge=router,
    )
    await live.migrate(db)
    dispatcher = WebhookDispatcher(db, [live])
    await dispatcher.migrate()
    await dispatcher.run()

A :class:`LiveEvals` is a target of a :class:`~honeyguide.server.WebhookDispatcher`, like a
webhook: the dispatcher finds the runs that end, in every worker process, and hands each
one over until it is taken. :class:`LiveEvals` decides whether the run is in the sample,
scores it with its checks and keeps the scores in the table ``hg_eval_live_scores``.
:func:`live_summary` and ``honeyguide eval live`` show how the runs did, by workflow
version and by check, with the runs that failed. Give live evals a dispatcher of their
own, so that a slow judge does not hold up your webhooks.

What a check gets to see:

* Only runs in the sample are read. Which runs are in it depends on the run id and the
  name of the live evals alone, so a run is decided the same way every time.
* A run tagged ``no-eval`` is never scored, nor runs of the tenants in
  ``exclude_tenants``.
* Before a check sees a run, its input, answer, state and calls pass through ``redact``,
  :meth:`Redactor.with_pii() <honeyguide.core.redaction.Redactor.with_pii>` by default:
  e-mail addresses, phone numbers, US social security numbers and secrets are masked, so a
  judge's model does not see them and the reasons that are kept do not hold them. Checks do
  not get the run's trace.
* Only the scores are kept: each check's name, value, verdict and reason, with the run's
  id, tenant, workflow and version. Not the run's data.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import hashlib
import re
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Protocol, cast

from pydantic import BaseModel, ConfigDict, Field, computed_field

from honeyguide.core.canonical import from_json, to_json
from honeyguide.core.clock import Clock, SystemClock
from honeyguide.core.db import Database, migrate
from honeyguide.core.errors import ConfigurationError, NotFoundError
from honeyguide.core.journal import RunRecord
from honeyguide.core.llm import ModelGateway
from honeyguide.core.redaction import Redactor
from honeyguide.core.stats import wilson_interval
from honeyguide.core.trace import Trace
from honeyguide.runtime.store import RunStore

from .case import EvalCase, _scorers
from .judge import LLMJudge
from .outcome import Outcome
from .review import EVALS_MIGRATIONS
from .scoring import Score, Scorer, grade
from .targets import EvalEnv

__all__ = [
    "LIVE_SKIP_TAG",
    "CheckRate",
    "LiveEvals",
    "LiveGroup",
    "LiveScore",
    "LiveSummary",
    "live_summary",
]

LIVE_SKIP_TAG = "no-eval"
"""Runs that carry this tag are never scored by live evals."""

_ENDED = ("completed", "failed", "stopped", "escalated", "cancelled")
_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:\-]*$")
_TRIES = 3  # a check that cannot give a verdict is tried this often before it counts as failed


class _Delivery(Protocol):
    """What :meth:`LiveEvals.deliver` needs of a dispatcher's delivery."""

    @property
    def body(self) -> dict[str, Any]: ...

    @property
    def attempt(self) -> int: ...

    @property
    def db(self) -> Database: ...

    @property
    def clock(self) -> Clock: ...


class LiveScore(BaseModel):
    """How one run did, as kept in ``hg_eval_live_scores``."""

    model_config = ConfigDict(frozen=True)

    evaluator: str
    """The name of the live evals that scored the run."""
    run_id: str
    """The run."""
    tenant_id: str
    """The run's tenant."""
    workflow: str
    """The run's workflow."""
    workflow_version: str
    """The version of the workflow that ran."""
    run_status: str
    """How the run ended."""
    passed: bool | None
    """Whether the run passed. ``None`` while a check waits for a person."""
    score: float
    """The weighted mean of the scores, as the rubric of :func:`~honeyguide.evals.grade` has it."""
    failed: list[str] = Field(default_factory=list)
    """The names of the checks that were not satisfied."""
    scores: list[Score] = Field(default_factory=list)
    """What each check said."""
    ended_at: float
    """When the run ended, in seconds since 1970."""
    scored_at: float
    """When it was scored."""


class CheckRate(BaseModel):
    """How often one check was satisfied."""

    model_config = ConfigDict(frozen=True)

    name: str
    """The check's name."""
    runs: int
    """Runs the check gave a verdict on."""
    passed: int
    """Runs it was satisfied with."""

    @computed_field  # type: ignore[prop-decorator]
    @property
    def pass_rate(self) -> float | None:
        """``passed`` divided by ``runs``. ``None`` without runs."""
        return self.passed / self.runs if self.runs else None


class LiveGroup(BaseModel):
    """The scored runs of one workflow version, by one live evals."""

    model_config = ConfigDict(frozen=True)

    evaluator: str
    """The name of the live evals."""
    workflow: str
    """The workflow."""
    workflow_version: str
    """The version of the workflow."""
    runs: int
    """Runs scored."""
    passed: int
    """Runs that passed."""
    failed: int
    """Runs that failed."""
    pending: int
    """Runs with a check that waits for a person."""
    checks: list[CheckRate] = Field(default_factory=list)
    """Each check, in the order the checks are listed."""
    failures: list[str] = Field(default_factory=list)
    """The ids of the latest runs that failed, the last one first."""
    first_ended_at: float
    """When the first of the runs ended, in seconds since 1970."""
    last_ended_at: float
    """When the last of them ended."""

    @computed_field  # type: ignore[prop-decorator]
    @property
    def pass_rate(self) -> float | None:
        """The share of the decided runs that passed. ``None`` when none is decided."""
        decided = self.passed + self.failed
        return self.passed / decided if decided else None

    @computed_field  # type: ignore[prop-decorator]
    @property
    def interval(self) -> tuple[float, float]:
        """The 95% confidence interval of the pass rate (Wilson)."""
        return wilson_interval(self.passed, self.passed + self.failed)


class LiveSummary(BaseModel):
    """What :func:`live_summary` found."""

    model_config = ConfigDict(frozen=True)

    since: float
    """Runs that ended from this moment on are counted, in seconds since 1970."""
    until: float
    """When the summary was made."""
    groups: list[LiveGroup] = Field(default_factory=list)
    """One for each live evals and workflow version, by name and version."""


@dataclass(frozen=True)
class LiveEvals:
    """Score a sample of the runs that end, with the checks of an eval suite.

    * ``name``: what the scores are kept under. Letters, digits, ``.``, ``_``, ``:`` and
      ``-``. Rename it and the scores start again from nothing.
    * ``checks``: the checks, as in an :class:`~honeyguide.evals.EvalCase`: scorers, or
      entries of a suite file such as ``{"status": "completed"}``. Checks that ask a person
      are not supported yet.
    * ``workflows``: only runs of these workflows. All of them when not given.
    * ``sample``: the share of the runs to score, above 0 and at most 1.
    * ``statuses``: how a run must have ended to be scored. Completed runs by default.
    * ``tenants`` and ``exclude_tenants``: only runs of these tenants, and never runs of
      those.
    * ``skip_tag``: runs that carry this tag are never scored. ``no-eval`` by default.
    * ``redact``: masks what checks see. :meth:`Redactor.disabled()
      <honeyguide.core.redaction.Redactor.disabled>` shows them the runs as they are.
    * ``judge``: the model gateway of judges that were given none of their own.
    * ``pass_mark``: as in a suite: with the default 1.0, every check must be satisfied.
    * ``max_per_hour``: score at most this many runs an hour, to cap what judges cost.
      Runs over the cap are not scored.
    * ``timeout``: seconds scoring one run may take.

    A check that cannot give a verdict, such as a judge whose model does not answer, is
    tried again when the dispatcher tries again, a few seconds and half a minute later
    with its default schedule. After the third try it counts as failed, with the error as
    its reason.
    """

    name: str
    checks: Sequence[Scorer | Mapping[str, Any] | str]
    workflows: Collection[str] | None = None
    sample: float = 0.1
    statuses: Collection[str] = ("completed",)
    tenants: Collection[str] | None = None
    exclude_tenants: Collection[str] = ()
    skip_tag: str | None = LIVE_SKIP_TAG
    redact: Redactor = field(default_factory=Redactor.with_pii, repr=False)
    judge: ModelGateway | None = field(default=None, repr=False)
    pass_mark: float = 1.0
    max_per_hour: int | None = None
    timeout: float = 120.0

    def __post_init__(self) -> None:
        if not isinstance(self.name, str) or not _NAME.fullmatch(self.name):
            raise ConfigurationError(
                f"live evals name {self.name!r} is not valid: use letters, digits, '.', '_', ':' and '-'"
            )
        scorers = _scorers(self.checks, f"live evals {self.name}: checks")
        if not scorers:
            raise ConfigurationError(f"live evals {self.name} need at least one check")
        for scorer in scorers:
            if scorer.asks_a_person:
                raise ConfigurationError(
                    f"live evals {self.name}: check {scorer.name} asks a person, which live evals do not support yet"
                )
            if isinstance(scorer, LLMJudge) and scorer._gateway is None and self.judge is None:
                raise ConfigurationError(
                    f"live evals {self.name}: check {scorer.name} needs a model: give the judge a gateway, "
                    "or pass judge= to LiveEvals"
                )
        if not 0 < self.sample <= 1:
            raise ConfigurationError("sample must be above 0 and at most 1")
        statuses = frozenset(self.statuses)
        unknown = sorted(statuses - set(_ENDED))
        if unknown or not statuses:
            raise ConfigurationError(f"statuses must be some of {', '.join(_ENDED)}")
        if not 0 < self.pass_mark <= 1:
            raise ConfigurationError("pass_mark must be above 0 and at most 1")
        if self.max_per_hour is not None and self.max_per_hour < 1:
            raise ConfigurationError("max_per_hour must be at least 1")
        if self.timeout <= 0:
            raise ConfigurationError("timeout must be above 0")
        object.__setattr__(self, "checks", tuple(scorers))
        object.__setattr__(self, "statuses", statuses)
        if self.workflows is not None:
            object.__setattr__(self, "workflows", frozenset(self.workflows))
        if self.tenants is not None:
            object.__setattr__(self, "tenants", frozenset(self.tenants))
        object.__setattr__(self, "exclude_tenants", frozenset(self.exclude_tenants))

    @staticmethod
    async def migrate(db: Database) -> None:
        """Create the table the scores are kept in (the evals package's migrations)."""
        await migrate(db, EVALS_MIGRATIONS)

    # -- the dispatcher's target -----------------------------------------------------------

    @property
    def id(self) -> str:
        """The name the dispatcher records deliveries under."""
        return f"evals:{self.name}"

    def wants(self, event_type: str, tenant_id: str) -> bool:
        """Whether the dispatcher should hand over events of this type and tenant."""
        if event_type not in {f"run.{status}" for status in self.statuses}:
            return False
        if self.tenants is not None and tenant_id not in self.tenants:
            return False
        return tenant_id not in self.exclude_tenants

    async def deliver(self, delivery: _Delivery) -> tuple[int | None, str | None]:
        """Score the run that ended, if it is in the sample. Called by the dispatcher."""
        run_id = str((delivery.body.get("data") or {}).get("run_id") or "")
        if not run_id:
            return None, None
        store = RunStore(delivery.db, delivery.clock)
        try:
            record = (await store.get_run(run_id)).record
        except NotFoundError:
            return None, None  # pruned since it ended
        if not self.selects(record):
            return None, None
        if self.max_per_hour is not None:
            recent = await delivery.db.fetch_val(
                "SELECT COUNT(*) FROM hg_eval_live_scores WHERE evaluator = :evaluator AND scored_at > :since",
                {"evaluator": self.name, "since": delivery.clock.now() - 3600.0},
            )
            if int(recent or 0) >= self.max_per_hour:
                return None, None
        await asyncio.wait_for(
            self.score_run(delivery.db, run_id, clock=delivery.clock, retry=delivery.attempt < _TRIES),
            self.timeout,
        )
        return None, None

    # -- deciding and scoring ----------------------------------------------------------------

    def sampled(self, run_id: str) -> bool:
        """Whether the run is in the sample. The same run is always decided the same way."""
        digest = hashlib.sha256(f"{self.name}:{run_id}".encode()).digest()
        return int.from_bytes(digest[:8], "big") / 2.0**64 < self.sample

    def selects(self, run: RunRecord) -> bool:
        """Whether these live evals score the run: how it ended, its mode, tenant, workflow,
        tags and the sample."""
        if run.mode != "live" or run.status.value not in self.statuses:
            return False
        if not self.wants(f"run.{run.status.value}", run.tenant_id):
            return False
        if self.workflows is not None and run.workflow not in self.workflows:
            return False
        if self.skip_tag is not None and self.skip_tag in run.tags:
            return False
        return self.sampled(run.run_id)

    async def score_run(
        self, db: Database, run_id: str, *, clock: Clock | None = None, retry: bool = False
    ) -> LiveScore | None:
        """Score one run now, whether it is in the sample or not, and keep the scores.

        A run that was scored before is not scored again: its scores are returned. Returns
        ``None`` for a run that does not exist. With ``retry``, a check that cannot give a
        verdict raises instead of counting as failed, so that the run can be tried again.
        """
        known = await self._stored(db, run_id)
        if known is not None:
            return known
        clock = clock or SystemClock()
        store = RunStore(db, clock)
        try:
            record = (await store.get_run(run_id)).record
        except NotFoundError:
            return None
        trace = Trace(run=record, events=await store.load_events(run_id))
        outcome = self._redacted(Outcome.from_trace(trace))
        case_id = (
            run_id if _NAME.fullmatch(run_id) else "run:" + hashlib.sha256(run_id.encode()).hexdigest()[:24]
        )
        scorers = cast(tuple[Scorer, ...], self.checks)  # made scorers by __post_init__
        case = EvalCase(id=case_id, input=self.redact.redact(record.input), expect=list(scorers))
        env = EvalEnv(
            suite=self.name, case_id=case_id, attempt=1, scope=record.scope, clock=clock, judge=self.judge
        )
        scores: list[Score] = []
        try:
            for scorer in case.expect:
                try:
                    score = await scorer.score(case, outcome, env)
                except ConfigurationError:
                    raise
                except Exception as exc:
                    if retry:
                        raise
                    score = Score(
                        name=scorer.name,
                        value=0.0,
                        passed=False,
                        reason=f"the check raised {type(exc).__name__}: {exc}",
                        weight=scorer.weight,
                        hard=scorer.hard,
                        details={"raised": True},
                    )
                if retry and score.details.get("judge_error"):
                    raise RuntimeError(f"check {score.name} gave no verdict: {score.reason}")
                scores.append(score)
        finally:
            await env.aclose()
        verdict = grade(scores, self.pass_mark)
        ended_at = record.ended_at if record.ended_at is not None else record.updated_at
        scored = LiveScore(
            evaluator=self.name,
            run_id=run_id,
            tenant_id=record.tenant_id,
            workflow=record.workflow,
            workflow_version=record.workflow_version,
            run_status=record.status.value,
            passed=verdict.passed,
            score=verdict.score,
            failed=verdict.failed,
            scores=scores,
            ended_at=ended_at,
            scored_at=clock.now(),
        )
        await db.execute(
            """
            INSERT INTO hg_eval_live_scores
                (evaluator, run_id, tenant_id, workflow, workflow_version, run_status, passed, score,
                 failed, scores, ended_at, scored_at)
            VALUES (:evaluator, :run_id, :tenant_id, :workflow, :workflow_version, :run_status, :passed,
                    :score, :failed, :scores, :ended_at, :scored_at)
            ON CONFLICT (evaluator, run_id) DO NOTHING
            """,
            {
                **scored.model_dump(exclude={"passed", "failed", "scores"}),
                "passed": None if scored.passed is None else int(scored.passed),
                "failed": to_json(scored.failed),
                "scores": to_json([score.model_dump(mode="json") for score in scored.scores]),
            },
        )
        return await self._stored(db, run_id) or scored

    def _redacted(self, outcome: Outcome) -> Outcome:
        redact = self.redact.redact
        steps = [
            step.model_copy(
                update={
                    "input": redact(step.input),
                    "output": redact(step.output),
                    "error": redact(step.error),
                }
            )
            for step in outcome.steps
        ]
        return outcome.model_copy(
            update={
                "output": redact(outcome.output),
                "error": redact(outcome.error),
                "state": redact(outcome.state),
                "steps": steps,
                "trace": None,
                "artifacts": {},
            }
        )

    async def _stored(self, db: Database, run_id: str) -> LiveScore | None:
        row = await db.fetch_one(
            f"SELECT {_COLUMNS} FROM hg_eval_live_scores WHERE evaluator = :evaluator AND run_id = :run_id",  # noqa: S608
            {"evaluator": self.name, "run_id": run_id},
        )
        return None if row is None else _score(row)


_COLUMNS = (
    "evaluator, run_id, tenant_id, workflow, workflow_version, run_status, passed, score, failed, scores, "
    "ended_at, scored_at"
)


def _score(row: Mapping[str, Any]) -> LiveScore:
    return LiveScore(
        evaluator=row["evaluator"],
        run_id=row["run_id"],
        tenant_id=row["tenant_id"],
        workflow=row["workflow"],
        workflow_version=row["workflow_version"],
        run_status=row["run_status"],
        passed=None if row["passed"] is None else bool(row["passed"]),
        score=float(row["score"]),
        failed=list(from_json(row["failed"])),
        scores=[Score.model_validate(score) for score in from_json(row["scores"])],
        ended_at=float(row["ended_at"]),
        scored_at=float(row["scored_at"]),
    )


async def live_summary(
    db: Database,
    *,
    since: float | dt.timedelta = dt.timedelta(days=7),
    evaluator: str | None = None,
    workflow: str | None = None,
    tenant: str | None = None,
    failures: int = 5,
    clock: Clock | None = None,
) -> LiveSummary:
    """How the runs that live evals scored did: one group per live evals and workflow version.

    ``since`` counts the runs that ended in this last stretch of time (a
    :class:`~datetime.timedelta` or seconds), seven days by default. ``evaluator``,
    ``workflow`` and ``tenant`` narrow it down. Each group lists the ids of up to
    ``failures`` runs that failed, the latest first.
    """
    seconds = since.total_seconds() if isinstance(since, dt.timedelta) else float(since)
    if seconds <= 0:
        raise ConfigurationError("since must be a length of time above 0")
    now = (clock or SystemClock()).now()
    where = ["ended_at >= :since"]
    params: dict[str, Any] = {"since": now - seconds}
    for column, value in (("evaluator", evaluator), ("workflow", workflow), ("tenant_id", tenant)):
        if value is not None:
            where.append(f"{column} = :{column}")
            params[column] = value
    rows = await db.fetch_all(
        f"SELECT {_COLUMNS} FROM hg_eval_live_scores WHERE {' AND '.join(where)} ORDER BY ended_at DESC, run_id",  # noqa: S608
        params,
    )
    grouped: dict[tuple[str, str, str], list[LiveScore]] = {}
    for row in rows:
        score = _score(row)
        grouped.setdefault((score.evaluator, score.workflow, score.workflow_version), []).append(score)
    groups = [_group(key, scored, failures) for key, scored in sorted(grouped.items())]
    return LiveSummary(since=now - seconds, until=now, groups=groups)


def _group(key: tuple[str, str, str], scored: Sequence[LiveScore], failures: int) -> LiveGroup:
    checks: dict[str, list[int]] = {}
    for run in reversed(scored):  # the oldest first, so that the checks keep their order
        for score in run.scores:
            counts = checks.setdefault(score.name, [0, 0])
            if not score.pending:
                counts[0] += 1
                counts[1] += int(score.passed)
    evaluator, workflow, version = key
    return LiveGroup(
        evaluator=evaluator,
        workflow=workflow,
        workflow_version=version,
        runs=len(scored),
        passed=sum(1 for run in scored if run.passed is True),
        failed=sum(1 for run in scored if run.passed is False),
        pending=sum(1 for run in scored if run.passed is None),
        checks=[CheckRate(name=name, runs=runs, passed=passed) for name, (runs, passed) in checks.items()],
        failures=[run.run_id for run in scored if run.passed is False][: max(0, failures)],
        first_ended_at=min(run.ended_at for run in scored),
        last_ended_at=max(run.ended_at for run in scored),
    )
