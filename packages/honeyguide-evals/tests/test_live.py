"""Live evals: which runs are scored, what checks see of them, what is kept, and the summary."""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any

import pytest
from pydantic import BaseModel

from honeyguide.core import END, START, Context, Graph, Message, ModelRequest, ModelResponse, RunRecord, Scope
from honeyguide.core.clock import Clock, FakeClock
from honeyguide.core.db import Database
from honeyguide.core.errors import ConfigurationError
from honeyguide.core.redaction import Redactor
from honeyguide.core.testing import ScriptedModel
from honeyguide.evals import (
    LIVE_SKIP_TAG,
    EvalCase,
    EvalEnv,
    LiveEvals,
    LLMJudge,
    Outcome,
    Score,
    Scorer,
    checks,
    human,
    live_summary,
)
from honeyguide.runtime import Runtime, RuntimeSettings

ACME = Scope.system("acme")
GLOBEX = Scope.system("globex")
EMAIL = "ana@example.com"


class State(BaseModel):
    question: str = ""
    answer: str = ""


async def reply(ctx: Context, state: State) -> dict[str, Any]:
    response = await ctx.model(ModelRequest(messages=[Message.user(state.question)]))
    return {"answer": response.content}


def support_model(request: ModelRequest) -> ModelResponse:
    question = request.messages[-1].content
    if "refund" in question:
        return ModelResponse(content=f"Your refund is on its way; we wrote to {EMAIL}.")
    return ModelResponse(content="I cannot help with that.")


@pytest.fixture
async def runtime(db: Database, fake_clock: FakeClock) -> Runtime:
    runtime = Runtime(
        db,
        clock=fake_clock,
        model=ScriptedModel(support_model),
        settings=RuntimeSettings(on_code_change="allow"),
    )
    await runtime.migrate()
    await LiveEvals.migrate(db)
    for version in ("1", "2"):
        graph = Graph("support", State, version=version)
        graph.add_node("reply", reply)
        graph.add_edge(START, "reply")
        graph.add_edge("reply", END)
        runtime.register(graph, default=version == "1")
    other = Graph("triage", State)
    other.add_node("reply", reply)
    other.add_edge(START, "reply")
    other.add_edge("reply", END)
    runtime.register(other)
    return runtime


async def run(runtime: Runtime, question: str, **options: Any) -> RunRecord:
    options.setdefault("scope", ACME)
    return await runtime.run(options.pop("workflow", "support"), {"question": question}, **options)


ANSWERS = checks.output(path="answer", contains="refund")


@dataclass
class FakeDelivery:
    """What a dispatcher hands to a target, without the dispatcher."""

    run_id: str
    db: Database
    clock: Clock
    attempt: int = 1

    @property
    def body(self) -> dict[str, Any]:
        return {"id": "evt_1", "type": "run.completed", "tenant_id": "acme", "data": {"run_id": self.run_id}}


class Seen(Scorer):
    """Keeps what it was shown."""

    name = "seen"

    def __init__(self) -> None:
        self.outcomes: list[Outcome] = []
        self.cases: list[EvalCase] = []

    async def score(self, case: EvalCase, outcome: Outcome, env: EvalEnv) -> Score:
        self.cases.append(case)
        self.outcomes.append(outcome)
        return self.result(True)


async def test_a_run_is_scored_with_the_checks_and_the_scores_are_kept(
    runtime: Runtime, db: Database
) -> None:
    live = LiveEvals("support-quality", checks=[checks.status("completed"), ANSWERS], sample=1.0)
    good = await run(runtime, "Where is my refund?")
    bad = await run(runtime, "Can you fix my printer?")

    scored = await live.score_run(db, good.run_id, clock=runtime.clock)
    failed = await live.score_run(db, bad.run_id, clock=runtime.clock)

    assert scored is not None and failed is not None
    assert (scored.passed, scored.failed, scored.workflow, scored.workflow_version) == (
        True,
        [],
        "support",
        "1",
    )
    assert (failed.passed, failed.failed, failed.run_status) == (False, ["output.answer"], "completed")
    assert [score.name for score in failed.scores] == ["status", "output.answer"]
    assert failed.scores[1].reason == "output.answer does not contain refund"
    assert await live.score_run(db, bad.run_id) == failed  # kept, and not scored again


async def test_checks_and_judges_see_the_run_with_personal_data_masked(
    runtime: Runtime, db: Database
) -> None:
    grader = ScriptedModel(['{"score": 0.2, "reason": "it shares an address"}'])
    seen = Seen()
    live = LiveEvals(
        "privacy",
        checks=[seen, checks.output(path="answer", equals="nothing"), LLMJudge("The reply is short.")],
        judge=grader,
    )
    record = await run(runtime, f"Where is my refund? I am {EMAIL}.")

    scored = await live.score_run(db, record.run_id, clock=runtime.clock)

    assert scored is not None and scored.passed is False
    outcome, case = seen.outcomes[0], seen.cases[0]
    assert case.input == {"question": "Where is my refund? I am [REDACTED:email]."}
    assert outcome.output == {"question": case.input["question"], "answer": outcome.state["answer"]}
    assert "[REDACTED:email]" in outcome.state["answer"]
    assert outcome.trace is None
    assert all(EMAIL not in json.dumps(step.model_dump()) for step in outcome.steps)
    assert EMAIL not in json.dumps([request.model_dump() for request in grader.calls])
    assert EMAIL not in scored.model_dump_json()
    assert [score.passed for score in scored.scores] == [True, False, False]


async def test_a_disabled_redactor_shows_checks_the_run_as_it_is(runtime: Runtime, db: Database) -> None:
    seen = Seen()
    live = LiveEvals("as-is", checks=[seen], redact=Redactor.disabled())
    record = await run(runtime, "Where is my refund?")

    await live.score_run(db, record.run_id)

    assert EMAIL in seen.outcomes[0].state["answer"]


async def test_live_evals_select_by_status_workflow_tenant_tag_and_sample(runtime: Runtime) -> None:
    live = LiveEvals(
        "pick", checks=[checks.status()], sample=1.0, workflows=["support"], exclude_tenants=["globex"]
    )
    plain = await run(runtime, "Where is my refund?")
    assert live.selects(plain)
    assert not live.selects(await run(runtime, "Where is my refund?", workflow="triage"))
    assert not live.selects(await run(runtime, "Where is my refund?", scope=GLOBEX))
    assert not live.selects(await run(runtime, "Where is my refund?", tags={LIVE_SKIP_TAG: "customer asked"}))
    assert not live.selects(plain.model_copy(update={"mode": "replay"}))
    failed_only = LiveEvals("failures", checks=[checks.status()], sample=1.0, statuses=["failed"])
    assert not failed_only.selects(plain)


def test_the_sample_is_the_share_asked_for_and_the_same_every_time() -> None:
    live = LiveEvals("sampled", checks=[checks.status()], sample=0.3)
    ids = [f"run_{n:05d}" for n in range(4000)]
    chosen = [run_id for run_id in ids if live.sampled(run_id)]
    assert 0.27 < len(chosen) / len(ids) < 0.33
    assert chosen == [run_id for run_id in ids if live.sampled(run_id)]
    other = LiveEvals("another", checks=[checks.status()], sample=0.3)
    assert chosen != [run_id for run_id in ids if other.sampled(run_id)]
    assert all(LiveEvals("all", checks=[checks.status()], sample=1.0).sampled(run_id) for run_id in ids[:50])


async def test_delivered_runs_are_scored_up_to_the_hourly_cap(
    runtime: Runtime, db: Database, fake_clock: FakeClock
) -> None:
    live = LiveEvals("capped", checks=[checks.status()], sample=1.0, max_per_hour=2)
    records = [await run(runtime, "Where is my refund?") for _ in range(3)]

    for record in records:
        assert await live.deliver(FakeDelivery(record.run_id, db, fake_clock)) == (None, None)
    assert [await live._stored(db, record.run_id) is not None for record in records] == [True, True, False]

    fake_clock.advance(3601)
    later = await run(runtime, "Where is my refund?")
    await live.deliver(FakeDelivery(later.run_id, db, fake_clock))
    assert await live._stored(db, later.run_id) is not None


async def test_a_run_that_is_gone_or_not_sampled_is_taken_and_not_scored(
    runtime: Runtime, db: Database, fake_clock: FakeClock
) -> None:
    live = LiveEvals("rare", checks=[checks.status()], sample=0.5)
    record = await run(runtime, "Where is my refund?")
    skipped = next(f"run_x{n}" for n in range(100) if not live.sampled(f"run_x{n}"))
    record = record.model_copy(update={"run_id": skipped})

    assert not live.selects(record)
    assert await live.deliver(FakeDelivery("run_does_not_exist", db, fake_clock)) == (None, None)
    assert await live.score_run(db, "run_does_not_exist") is None


class Down:
    """A model gateway that does not answer."""

    def __init__(self) -> None:
        self.calls = 0

    async def complete(self, request: ModelRequest, **_: Any) -> ModelResponse:
        self.calls += 1
        raise ConnectionError("the judge's model is down")


async def test_a_judge_that_does_not_answer_is_tried_again_then_counts_as_failed(
    runtime: Runtime, db: Database, fake_clock: FakeClock
) -> None:
    down = Down()
    live = LiveEvals(
        "judged", checks=[checks.status(), LLMJudge("The reply is kind.")], sample=1.0, judge=down
    )  # type: ignore[arg-type]
    record = await run(runtime, "Where is my refund?")

    for attempt in (1, 2):
        with pytest.raises(RuntimeError, match="check judge gave no verdict"):
            await live.deliver(FakeDelivery(record.run_id, db, fake_clock, attempt=attempt))
        assert await live._stored(db, record.run_id) is None
    await live.deliver(FakeDelivery(record.run_id, db, fake_clock, attempt=3))

    scored = await live._stored(db, record.run_id)
    assert scored is not None and scored.failed == ["judge"]
    assert "the judge gave no grade: ConnectionError" in scored.scores[1].reason
    assert down.calls == 3


class Broken(Scorer):
    name = "broken"

    async def score(self, case: EvalCase, outcome: Outcome, env: EvalEnv) -> Score:
        raise KeyError("answer")


async def test_a_check_that_raises_counts_as_failed_unless_the_run_is_to_be_tried_again(
    runtime: Runtime, db: Database
) -> None:
    live = LiveEvals("buggy", checks=[Broken()])
    record = await run(runtime, "Where is my refund?")

    with pytest.raises(KeyError):
        await live.score_run(db, record.run_id, retry=True)
    scored = await live.score_run(db, record.run_id)

    assert scored is not None and scored.passed is False
    assert scored.scores[0].reason == "the check raised KeyError: 'answer'"


async def test_the_summary_groups_runs_by_workflow_version_and_check(
    runtime: Runtime, db: Database, fake_clock: FakeClock
) -> None:
    live = LiveEvals("support-quality", checks=[checks.status(), ANSWERS], sample=1.0)
    other = LiveEvals("tone", checks=[checks.status()], sample=1.0)
    old = await run(runtime, "Where is my refund?")
    fake_clock.advance(10 * 86_400)
    runs = []
    for question, options in [
        ("Where is my refund?", {}),
        ("Fix my printer", {}),
        ("Where is my refund?", {"version": "2"}),
        ("Fix my printer", {"version": "2"}),
        ("Fix my fax", {"version": "2"}),
        ("Where is my refund?", {"scope": GLOBEX}),
    ]:
        fake_clock.advance(1)
        runs.append(await run(runtime, question, **options))
    for record in [old, *runs]:
        await live.score_run(db, record.run_id, clock=fake_clock)
    await other.score_run(db, runs[0].run_id, clock=fake_clock)

    summary = await live_summary(db, clock=fake_clock)

    assert [(g.evaluator, g.workflow_version, g.runs, g.passed, g.failed) for g in summary.groups] == [
        ("support-quality", "1", 3, 2, 1),
        ("support-quality", "2", 3, 1, 2),
        ("tone", "1", 1, 1, 0),
    ]
    version_two = summary.groups[1]
    assert [(c.name, c.runs, c.passed) for c in version_two.checks] == [
        ("status", 3, 3),
        ("output.answer", 3, 1),
    ]
    assert version_two.failures == [runs[4].run_id, runs[3].run_id]
    assert version_two.pass_rate == pytest.approx(1 / 3)
    low, high = version_two.interval
    assert 0 < low < 1 / 3 < high < 1
    dumped = summary.model_dump(mode="json")
    assert dumped["groups"][1]["pass_rate"] == pytest.approx(1 / 3)
    assert dumped["groups"][1]["checks"][1]["pass_rate"] == pytest.approx(1 / 3)

    narrowed = await live_summary(
        db, clock=fake_clock, evaluator="support-quality", tenant="globex", failures=0
    )
    assert [(g.workflow_version, g.runs, g.failures) for g in narrowed.groups] == [("1", 1, [])]
    everything = await live_summary(db, clock=fake_clock, since=30 * 86_400, evaluator="support-quality")
    assert sum(g.runs for g in everything.groups) == 7


@pytest.mark.parametrize(
    ("options", "problem"),
    [
        ({"name": "has space"}, "is not valid"),
        ({"checks": []}, "at least one check"),
        ({"checks": [human("Is it kind?")]}, "asks a person"),
        ({"checks": [LLMJudge("Is it kind?")]}, "needs a model"),
        ({"sample": 0}, "sample must be above 0"),
        ({"sample": 1.5}, "sample must be above 0"),
        ({"statuses": ["done"]}, "statuses must be some of"),
        ({"max_per_hour": 0}, "max_per_hour must be at least 1"),
        ({"pass_mark": 0}, "pass_mark must be above 0"),
        ({"timeout": 0}, "timeout must be above 0"),
    ],
)
def test_live_evals_refuse_what_they_cannot_do(options: dict[str, Any], problem: str) -> None:
    settings: dict[str, Any] = {"name": "checked", "checks": [checks.status()], **options}
    with pytest.raises(ConfigurationError, match=problem):
        LiveEvals(**settings)


def test_live_evals_are_a_target_of_the_dispatcher_for_the_runs_they_want() -> None:
    live = LiveEvals("target", checks=[checks.status()], statuses=["completed", "failed"], tenants=["acme"])
    assert live.id == "evals:target"
    assert live.wants("run.completed", "acme") and live.wants("run.failed", "acme")
    assert not live.wants("run.completed", "globex")
    assert not live.wants("run.stopped", "acme")
    assert not live.wants("approval.requested", "acme")
