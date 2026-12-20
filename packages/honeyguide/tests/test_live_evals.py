"""Live evals behind a real webhook dispatcher, and ``honeyguide eval live``.

The runs, the dispatcher and the scores share one database and one fake clock, so the
dispatcher's retries come due when the test moves the clock on.
"""

from __future__ import annotations

import asyncio
import json
import os
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest
from click.testing import CliRunner
from pydantic import BaseModel

from honeyguide.cli.main import cli
from honeyguide.core import END, START, Context, Graph, Message, ModelRequest, ModelResponse, Scope
from honeyguide.core.clock import FakeClock
from honeyguide.core.db import Database, connect
from honeyguide.core.testing import PG_DSN_ENV, ScriptedModel, open_test_database
from honeyguide.evals import LiveEvals, LLMJudge, checks, live_summary
from honeyguide.runtime import Runtime, RuntimeSettings
from honeyguide.server import WebhookDispatcher

SCOPE = Scope.system("acme")


class State(BaseModel):
    question: str = ""
    answer: str = ""


async def reply(ctx: Context, state: State) -> dict[str, Any]:
    response = await ctx.model(ModelRequest(messages=[Message.user(state.question)]))
    return {"answer": response.content}


def answer(request: ModelRequest) -> ModelResponse:
    question = request.messages[-1].content
    return ModelResponse(content="Your refund is on its way." if "refund" in question else "No idea.")


def _databases() -> list[Any]:
    marks = [pytest.mark.postgres]
    if not os.environ.get(PG_DSN_ENV):
        marks.append(pytest.mark.skip(reason=f"{PG_DSN_ENV} is not set"))
    return [pytest.param("sqlite", id="sqlite"), pytest.param("postgres", id="postgres", marks=marks)]


async def open_runtime(db: Database, clock: FakeClock) -> Runtime:
    runtime = Runtime(
        db, clock=clock, model=ScriptedModel(answer), settings=RuntimeSettings(on_code_change="allow")
    )
    await runtime.migrate()
    await LiveEvals.migrate(db)
    graph = Graph("support", State)
    graph.add_node("reply", reply)
    graph.add_edge(START, "reply")
    graph.add_edge("reply", END)
    runtime.register(graph)
    return runtime


@pytest.fixture(params=_databases())
async def runtime(request: pytest.FixtureRequest) -> AsyncIterator[Runtime]:
    db, cleanup = await open_test_database(request.param)
    try:
        yield await open_runtime(db, FakeClock())
    finally:
        await cleanup()


async def test_the_dispatcher_hands_each_run_that_ends_to_live_evals_once(runtime: Runtime) -> None:
    grader = ScriptedModel(lambda request: ModelResponse(content='{"score": 0.9, "reason": "clear"}'))
    live = LiveEvals(
        "support-quality",
        checks=[checks.output(path="answer", contains="refund"), LLMJudge("The reply is clear.")],
        sample=1.0,
        judge=grader,
        pass_mark=0.9,  # a judge's 0.9 and a check's 1.0 make 0.95
    )
    dispatcher = WebhookDispatcher(runtime.db, [live], clock=runtime.clock)
    await dispatcher.migrate()
    await dispatcher.tick()  # what ended before the first round is not handed over
    clock: FakeClock = runtime.clock  # type: ignore[assignment]
    clock.advance(1)
    for question in ("Where is my refund?", "Where is my refund?", "Fix my printer"):
        await runtime.run("support", {"question": question}, scope=SCOPE)

    tick = await dispatcher.tick()

    assert (tick.found, tick.queued, tick.delivered) == (3, 3, 3)
    assert len(grader.calls) == 3
    summary = await live_summary(runtime.db, clock=runtime.clock)
    (group,) = summary.groups
    assert (group.runs, group.passed, group.failed) == (3, 2, 1)
    assert [(check.name, check.passed) for check in group.checks] == [("output.answer", 2), ("judge", 3)]
    assert (await dispatcher.tick()).delivered == 0
    assert len(grader.calls) == 3, "each run is scored once"
    await dispatcher.aclose()


def test_eval_live_shows_the_pass_rates_by_workflow_version_and_check(tmp_path: Path) -> None:
    url = f"sqlite:///{tmp_path / 'live.db'}"

    async def prepare() -> list[str]:
        async with connect(url) as db:
            clock = FakeClock(start=1_766_188_800.0)
            runtime = await open_runtime(db, clock)
            live = LiveEvals(
                "support-quality", checks=[checks.status(), checks.output(path="answer", contains="refund")]
            )
            run_ids = []
            for question in ("Where is my refund?", "Fix my printer", "Where is my refund?"):
                clock.advance(60)
                record = await runtime.run("support", {"question": question}, scope=SCOPE)
                await live.score_run(db, record.run_id, clock=clock)
                run_ids.append(record.run_id)
            return run_ids

    run_ids = asyncio.run(prepare())
    runner = CliRunner()

    shown = runner.invoke(cli, ["eval", "live", "--db", url, "--since", "3650d"], prog_name="honeyguide")
    assert shown.exit_code == 0, shown.output
    assert shown.output.splitlines() == [
        "support-quality: workflow support, version 1",
        "  3 runs scored: 2 passed, 1 failed",
        "  pass rate 66.7% (95% interval 20.8% to 93.9%)",
        "  check          passed  rate",
        "  status         3/3     100.0%",
        "  output.answer  2/3     66.7%",
        f"  latest failures: {run_ids[1]}",
        "  runs that ended from 2025-12-20 00:01:00 to 2025-12-20 00:03:00 UTC",
    ]

    as_json = runner.invoke(
        cli, ["eval", "live", "--db", url, "--since", "3650d", "--json"], prog_name="honeyguide"
    )
    assert as_json.exit_code == 0, as_json.output
    (group,) = json.loads(as_json.output)["groups"]
    assert (group["runs"], group["passed"], group["failed"], group["failures"]) == (3, 2, 1, [run_ids[1]])

    recent = runner.invoke(cli, ["eval", "live", "--db", url, "--since", "1h"], prog_name="honeyguide")
    assert recent.exit_code == 0, recent.output
    assert recent.output.startswith("no runs that ended since ")


def test_eval_live_says_when_the_database_has_no_scores_yet(tmp_path: Path) -> None:
    url = f"sqlite:///{tmp_path / 'empty.db'}"

    async def create() -> None:
        async with connect(url) as db:
            await db.execute("CREATE TABLE something (id INTEGER)")

    asyncio.run(create())
    result = CliRunner().invoke(cli, ["eval", "live", "--db", url], prog_name="honeyguide")
    assert result.exit_code == 2
    assert "this database has no live eval scores yet: run `honeyguide db migrate` first" in result.output
