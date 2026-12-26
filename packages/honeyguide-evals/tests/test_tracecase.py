"""Eval cases made from recorded runs."""

from __future__ import annotations

import json
import tempfile
from pathlib import Path
from typing import Any

import pytest
import yaml
from pydantic import BaseModel

from honeyguide.core import END, START, Context, Graph, Message, ModelRequest, ModelResponse, Scope
from honeyguide.core.clock import FakeClock
from honeyguide.core.errors import ConfigurationError
from honeyguide.core.scope import Principal
from honeyguide.core.testing import ScriptedModel
from honeyguide.core.tools import tool
from honeyguide.core.trace import Trace
from honeyguide.evals import (
    EvalCase,
    EvalEnv,
    Suite,
    WorkflowTarget,
    add_trace,
    case_from_trace,
    checks,
    load_suite,
    run_suite,
    save_suite,
    suite_from_traces,
)
from honeyguide.evals.scoring import scorer_entry
from honeyguide.runtime import Runtime

DANA = Scope(tenant_id="acme", principal=Principal(id="dana", kind="user", roles=("agent",)), account_id="A1")


class Question(BaseModel):
    text: str
    plan: str = ""
    reply: str = ""


@tool
async def lookup_plan(account: str) -> dict[str, str]:
    """Look up the plan of an account."""
    return {"account": account, "plan": "pro"}


async def answer(ctx: Context, state: Question) -> dict[str, Any]:
    plan = await ctx.tool(lookup_plan, {"account": "A1"})
    response = await ctx.model(
        ModelRequest(messages=[Message.user(f"({plan['plan']}) {state.text}")], task_type="answer")
    )
    return {"plan": plan["plan"], "reply": response.content}


def helpdesk() -> Graph[Question]:
    graph = Graph("helpdesk", Question)
    graph.add_node("answer", answer)
    graph.add_edge(START, "answer")
    graph.add_edge("answer", END)
    return graph


class Helpdesk:
    """Builds a runtime whose model gives the same reply to everything."""

    def __init__(self, reply: str = "Use the export button.") -> None:
        self.reply = reply
        self.asked = 0

    def _model(self, request: ModelRequest) -> ModelResponse:
        self.asked += 1
        return ModelResponse(content=self.reply)

    async def __call__(self, case: EvalCase, env: EvalEnv) -> Runtime:
        runtime = Runtime(await env.database(), model=ScriptedModel(self._model), clock=env.clock)
        await runtime.migrate()
        runtime.register(helpdesk())
        return runtime


def read_trace(file: str | Path) -> Trace:
    return Trace.from_json(Path(file).read_text(encoding="utf-8"))


async def record(text: str = "How do I export?", *, run: str = "one") -> Trace:
    """Run the helpdesk once, as a person of the tenant acme, and return the trace."""
    suite = Suite("recording", cases=[EvalCase(run, {"text": text}, scope=DANA)])
    with tempfile.TemporaryDirectory() as folder:
        result = await run_suite(
            suite,
            WorkflowTarget("helpdesk", Helpdesk()),
            clock=FakeClock(),
            traces_dir=folder,
            save_traces="all",
        )
        assert result.passes == 1, result.summary()
        file = result.case(run).attempts[0].trace_file
        assert file is not None
        return read_trace(file)


# -- one case -----------------------------------------------------------------------------------


async def test_a_trace_becomes_a_case_that_has_to_come_out_the_same() -> None:
    trace = await record()

    case = case_from_trace(trace)

    assert case.id == trace.run.run_id
    assert case.input == {"text": "How do I export?"}
    assert case.description == "recorded run of helpdesk"
    assert case.trace is trace
    assert case.replay == "recorded"
    assert [scorer_entry(scorer) for scorer in case.expect] == [
        {"matches_recording": ["status", "output", "writes"]}
    ]
    assert case.scope is None
    scope = case.scope_for(Scope.system("other"))
    assert (scope.tenant_id, scope.principal.id, scope.account_id) == ("acme", "dana", "A1")


async def test_settings_of_the_case() -> None:
    trace = await record()

    case = case_from_trace(
        trace,
        id="export-question",
        description="A customer asks how to export.",
        compare=["status", "path"],
        replay="evidence",
        tags=["export", "regression"],
        runs=5,
        metadata={"ticket": "T-81"},
    )

    assert (case.id, case.description) == ("export-question", "A customer asks how to export.")
    assert (case.replay, case.tags, case.runs) == ("evidence", ("export", "regression"), 5)
    assert case.metadata == {"ticket": "T-81"}
    assert scorer_entry(case.expect[0]) == {"matches_recording": ["status", "path"]}


async def test_checks_of_your_own_replace_the_comparison() -> None:
    trace = await record()

    case = case_from_trace(
        trace,
        expect=[checks.output("reply", contains="export"), {"tool_called": "lookup_plan"}, "no_action"],
    )

    assert [scorer.name for scorer in case.expect] == ["output.reply", "tool_called:lookup_plan", "no_action"]
    assert [scorer_entry(scorer) for scorer in case.expect][1:] == [
        {"tool_called": "lookup_plan"},
        {"no_action": None},
    ]
    assert case_from_trace(trace, expect=[]).expect == []
    with pytest.raises(ConfigurationError, match="case_from_trace: expect"):
        case_from_trace(trace, expect=[{"no_such_check": 1}])


async def test_a_run_id_that_is_no_case_id_is_made_into_one() -> None:
    trace = await record()
    odd = trace.model_copy(update={"run": trace.run.model_copy(update={"run_id": "run/2026 12#18"})})

    assert case_from_trace(odd).id == "run_2026_12_18"


async def test_a_trace_can_be_read_from_a_file(tmp_path: Path) -> None:
    trace = await record()
    file = tmp_path / "export.json"
    file.write_text(trace.to_json(), encoding="utf-8")

    for source in (file, str(file)):
        case = case_from_trace(source, id="from-file")
        assert case.trace is not None
        assert case.trace.run.run_id == trace.run.run_id
        assert case.input == {"text": "How do I export?"}


def test_a_file_that_is_missing_or_is_no_trace_is_named(tmp_path: Path) -> None:
    missing = tmp_path / "nowhere.json"
    wrong = tmp_path / "wrong.json"
    wrong.write_text('{"run": "not a run"}', encoding="utf-8")
    broken = tmp_path / "broken.json"
    broken.write_text("{", encoding="utf-8")

    with pytest.raises(ConfigurationError, match=r"cannot read the trace .*nowhere\.json: No such file"):
        case_from_trace(missing)
    with pytest.raises(ConfigurationError, match=r"wrong\.json is not a trace"):
        case_from_trace(wrong)
    with pytest.raises(ConfigurationError, match=r"broken\.json is not a trace"):
        case_from_trace(broken)


# -- the case, run again ------------------------------------------------------------------------


async def test_the_recorded_case_passes_against_the_same_code_without_asking_the_model() -> None:
    trace = await record()
    desk = Helpdesk(reply="Something else entirely.")

    result = await run_suite(
        Suite("regressions", cases=[case_from_trace(trace, id="export")]),
        WorkflowTarget("helpdesk", desk),
        clock=FakeClock(),
    )

    assert result.passes == 1, result.summary()
    assert desk.asked == 0  # every answer came from the recording
    assert result.case("export").attempts[0].output["reply"] == "Use the export button."


async def test_the_same_case_on_the_same_evidence_shows_what_a_new_model_would_say() -> None:
    trace = await record()
    desk = Helpdesk(reply="Something else entirely.")

    result = await run_suite(
        Suite("regressions", cases=[case_from_trace(trace, id="export", replay="evidence")]),
        WorkflowTarget("helpdesk", desk),
        clock=FakeClock(),
    )

    attempt = result.case("export").attempts[0]
    assert desk.asked == 1
    assert attempt.passed is False
    assert attempt.failed_checks()[0].name == "matches_recording"
    assert "output" in attempt.failed_checks()[0].reason


# -- many cases, and suite files ----------------------------------------------------------------


async def test_a_suite_of_recorded_runs(tmp_path: Path) -> None:
    first = await record("How do I export?", run="a")
    second = await record("Where is my invoice?", run="b")
    file = tmp_path / "second.json"
    file.write_text(second.to_json(), encoding="utf-8")

    suite = suite_from_traces("production", [first, file], replay="evidence", tags=["recorded"])

    assert suite.name == "production"
    assert [case.id for case in suite.cases] == [first.run.run_id, second.run.run_id]
    assert [case.input["text"] for case in suite.cases] == ["How do I export?", "Where is my invoice?"]
    assert {case.replay for case in suite.cases} == {"evidence"}
    assert {case.tags for case in suite.cases} == {("recorded",)}
    with pytest.raises(ConfigurationError, match="two cases are named"):
        suite_from_traces("twice", [first, first])


@pytest.mark.parametrize("suffix", [".yaml", ".json"])
async def test_adding_a_trace_creates_the_suite_file_and_keeps_the_trace_next_to_it(
    tmp_path: Path, suffix: str
) -> None:
    trace = await record()
    file = tmp_path / "evals" / f"regressions{suffix}"

    case = add_trace(file, trace, id="export", tags=["recorded"])

    assert case.id == "export"
    text = file.read_text(encoding="utf-8")
    data = json.loads(text) if suffix == ".json" else yaml.safe_load(text)
    assert data == {
        "suite": "regressions",
        "runs": 1,
        "cases": [
            {
                "id": "export",
                "description": "recorded run of helpdesk",
                "trace": "traces/export.json",
                "replay": "recorded",
                "tags": ["recorded"],
                "expect": [{"matches_recording": ["status", "output", "writes"]}],
            }
        ],
    }
    kept = Trace.from_json((tmp_path / "evals" / "traces" / "export.json").read_text(encoding="utf-8"))
    assert kept.run.run_id == trace.run.run_id
    assert len(kept.ordered_calls()) == len(trace.ordered_calls()) == 2


async def test_adding_to_a_suite_keeps_what_is_there(tmp_path: Path) -> None:
    file = tmp_path / "desk.yaml"
    written = Suite(
        "support-desk",
        description="What the desk must get right.",
        runs=5,
        scope="acme",
        target="desk.app:target",
        checks=["no_action"],
        cases=[
            EvalCase("greeting", {"text": "hello"}, expect=[{"output": {"path": "reply", "exists": True}}])
        ],
    )
    save_suite(written, file)
    first, second = await record(run="a"), await record("Where is my invoice?", run="b")

    add_trace(file, first, id="export")
    add_trace(file, second, id="invoice", replay="evidence", expect=[{"tool_called": "lookup_plan"}])

    suite = load_suite(file)
    assert (suite.name, suite.description, suite.runs, suite.target) == (
        "support-desk",
        "What the desk must get right.",
        5,
        "desk.app:target",
    )
    assert suite.scope is not None
    assert suite.scope.tenant_id == "acme"
    assert [scorer.name for scorer in suite.checks] == ["no_action"]
    assert yaml.safe_load(file.read_text(encoding="utf-8"))["checks"] == ["no_action"]
    assert [case.id for case in suite.cases] == ["greeting", "export", "invoice"]
    assert suite.case("greeting").input == {"text": "hello"}
    assert suite.case("greeting").trace is None
    export, invoice = suite.case("export"), suite.case("invoice")
    assert export.trace is not None
    assert invoice.trace is not None
    assert (export.replay, invoice.replay) == ("recorded", "evidence")
    assert export.trace.run.run_id == first.run.run_id
    assert invoice.input == {"text": "Where is my invoice?"}
    assert [scorer_entry(scorer) for scorer in invoice.expect] == [{"tool_called": "lookup_plan"}]
    assert sorted(path.name for path in (tmp_path / "traces").iterdir()) == ["export.json", "invoice.json"]


async def test_a_case_id_is_not_added_twice(tmp_path: Path) -> None:
    file = tmp_path / "regressions.yaml"
    trace = await record()
    add_trace(file, trace, id="export")
    before = file.read_text(encoding="utf-8")

    with pytest.raises(ConfigurationError, match="suite regressions already has a case named export"):
        add_trace(file, trace, id="export")

    assert file.read_text(encoding="utf-8") == before


async def test_the_recording_of_another_suite_is_not_overwritten(tmp_path: Path) -> None:
    first, second = await record("How do I export?"), await record("Where is my invoice?")
    add_trace(tmp_path / "desk.yaml", first, id="question")

    with pytest.raises(ConfigurationError, match=r"question\.json holds another recording"):
        add_trace(tmp_path / "other.yaml", second, id="question")
    assert not (tmp_path / "other.yaml").exists()
    add_trace(tmp_path / "other.yaml", second, id="another-question")
    add_trace(tmp_path / "same.yaml", first, id="question")  # the same recording can be shared

    assert load_suite(tmp_path / "desk.yaml").case("question").input == {"text": "How do I export?"}
    assert load_suite(tmp_path / "same.yaml").case("question").input == {"text": "How do I export?"}


async def test_a_suite_file_made_from_traces_runs(tmp_path: Path) -> None:
    file = tmp_path / "regressions.yaml"
    add_trace(file, await record(run="a"), id="export")
    add_trace(file, await record("Where is my invoice?", run="b"), id="invoice")
    desk = Helpdesk(reply="A changed prompt says this.")

    result = await run_suite(load_suite(file), WorkflowTarget("helpdesk", desk), clock=FakeClock())

    assert (result.passes, result.runs) == (2, 2), result.summary()
    assert desk.asked == 0
