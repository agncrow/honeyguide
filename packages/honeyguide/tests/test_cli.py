"""The ``honeyguide`` command: eval suites, saved results, traces, reviews and the database."""

from __future__ import annotations

import asyncio
import importlib
import json
import os
import sys
import uuid
from collections.abc import Iterator
from importlib.metadata import version
from pathlib import Path
from typing import Any

import pytest
from click.testing import CliRunner, Result

from honeyguide.cli.main import cli
from honeyguide.core.testing import PG_DSN_ENV
from honeyguide.core.trace import Trace
from honeyguide.evals import Baseline, SuiteResult, load_suite

APP = '''
from typing import Any

from pydantic import BaseModel

from honeyguide.core import END, START, Context, Graph, Message, ModelRequest, ModelResponse
from honeyguide.core.testing import ScriptedModel
from honeyguide.evals import EvalCase, EvalEnv, Suite, WorkflowTarget, checks
from honeyguide.runtime import Runtime


def answer(question: dict[str, Any]) -> dict[str, str]:
    """A desk that knows refunds."""
    text = question["text"]
    if "crash" in text:
        raise RuntimeError("the desk is closed")
    if "refund" in text:
        return {"kind": "billing", "reply": "Refunded."}
    return {"kind": "other", "reply": "Done."}


def careless(question: dict[str, Any]) -> dict[str, str]:
    """A desk that files everything under other."""
    return {"kind": "other", "reply": ""}


not_a_target = 42

python_suite = Suite(
    "desk-in-python",
    runs=2,
    cases=[EvalCase("refund", {"text": "a refund please"}, expect=[checks.output("kind", equals="billing")])],
)


class Question(BaseModel):
    text: str
    reply: str = ""


async def reply(ctx: Context, state: Question) -> dict[str, Any]:
    response = await ctx.model(ModelRequest(messages=[Message.user(state.text)], task_type="answer"))
    return {"reply": response.content}


def helpdesk() -> Graph[Question]:
    graph = Graph("helpdesk", Question)
    graph.add_node("reply", reply)
    graph.add_edge(START, "reply")
    graph.add_edge("reply", END)
    return graph


def desk(words: str):
    async def build(case: EvalCase, env: EvalEnv) -> Runtime:
        model = ScriptedModel(lambda request: ModelResponse(content=words), model="small")
        runtime = Runtime(await env.database(), model=model, clock=env.clock)
        await runtime.migrate()
        runtime.register(helpdesk())
        return runtime

    return build


workflow = WorkflowTarget("helpdesk", desk("Use the export button."))
changed_workflow = WorkflowTarget("helpdesk", desk("Ask your admin."))
'''

SUITE = """
suite: desk
runs: 5
target: {module}:answer
cases:
  - id: refund
    description: A customer asks for a refund.
    input: {{text: "I want a refund."}}
    expect:
      - output: {{path: kind, equals: billing}}
  - id: address
    tags: [account]
    input: {{text: "Change my address."}}
    expect:
      - output: {{path: kind, equals: other}}
"""


class Project:
    """A folder with a small app and a suite file in it. Commands are run from there."""

    def __init__(self, folder: Path, module: str) -> None:
        self.folder = folder
        self.module = module
        self.runner = CliRunner()

    def run(self, *arguments: str | Path, code: int = 0, env: dict[str, str] | None = None) -> Result:
        result = self.runner.invoke(
            cli, [str(argument) for argument in arguments], env=env, prog_name="honeyguide"
        )
        assert result.exit_code == code, (result.exit_code, result.output, result.exception)
        return result

    def file(self, name: str) -> Path:
        return self.folder / name


@pytest.fixture
def project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Project]:
    module = f"desk_{uuid.uuid4().hex[:10]}"
    (tmp_path / f"{module}.py").write_text(APP, encoding="utf-8")
    (tmp_path / "suite.yaml").write_text(SUITE.format(module=module), encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    # The command makes the working folder importable. Undo that after the test.
    monkeypatch.setattr(sys, "path", list(sys.path))
    monkeypatch.delenv("HONEYGUIDE_DATABASE_URL", raising=False)
    monkeypatch.delenv("HONEYGUIDE_DATABASE_SCHEMA", raising=False)
    yield Project(tmp_path, module)
    sys.modules.pop(module, None)


# -- the command itself ----------------------------------------------------------------------------


def test_the_command_lists_its_groups(project: Project) -> None:
    output = project.run("--help").output

    assert "db " in output
    assert "eval " in output
    assert "trace " in output
    assert project.run("--version").output.strip() == f"honeyguide, version {version('honeyguide')}"


# -- suites ----------------------------------------------------------------------------------------


def test_cases_lists_the_cases_of_a_suite_with_their_checks(project: Project) -> None:
    output = project.run("eval", "cases", "suite.yaml").output

    assert output.splitlines() == [
        f"suite desk: 2 cases, 5 runs each, target {project.module}:answer",
        "  refund: output.kind",
        "  address: output.kind  (tags account)",
    ]
    assert project.run("eval", "cases", "suite.yaml", "--tag", "account").output.splitlines() == [
        f"suite desk: 1 case, 5 runs each, target {project.module}:answer",
        "  address: output.kind  (tags account)",
    ]


def test_a_suite_written_in_python_is_named_by_module_and_attribute(project: Project) -> None:
    output = project.run("eval", "cases", f"{project.module}:python_suite").output

    assert output.splitlines() == ["suite desk-in-python: 1 case, 2 runs each", "  refund: output.kind"]


def test_a_mistake_in_a_suite_file_ends_with_exit_code_2_and_says_what_is_wrong(project: Project) -> None:
    project.file("broken.yaml").write_text(
        "suite: desk\ncases:\n  - id: a\n    expects: []\n", encoding="utf-8"
    )

    result = project.run("eval", "cases", "broken.yaml", code=2)

    assert result.output.strip() == "Error: case a: unknown settings expects"
    assert "Traceback" not in result.output
    assert "cannot read" in project.run("eval", "cases", "missing.yaml", code=2).output


# -- running a suite -------------------------------------------------------------------------------


def test_a_suite_file_is_read_in_any_unicode_encoding(project: Project) -> None:
    text = SUITE.format(module=project.module).replace("my address", "my addréss")
    for encoding in ("utf-8-sig", "utf-16"):
        project.file("other.yaml").write_bytes(text.encode(encoding))
        assert project.run("eval", "cases", "other.yaml").output.startswith("suite desk: 2 cases")
        in_json = json.dumps({"suite": "désk", "cases": [{"id": "a"}]}, ensure_ascii=False)
        project.file("other.json").write_bytes(in_json.encode(encoding))
        assert project.run("eval", "cases", "other.json").output.startswith("suite désk: 1 case")

    project.file("other.yaml").write_bytes(text.encode("latin-1"))
    assert "other.yaml cannot be parsed" in project.run("eval", "cases", "other.yaml", code=2).output


def test_run_reports_the_pass_rate_of_every_case(project: Project) -> None:
    result = project.run("eval", "run", "suite.yaml", "--quiet")

    assert result.output.splitlines() == [
        "case     passed  rate   95% interval   failed checks",
        "refund    5/5    100%   0.57 to 1.00",
        "address   5/5    100%   0.57 to 1.00",
        "all      10/10   100%   0.72 to 1.00",
    ]


def test_run_shows_one_mark_per_attempt_while_it_works(project: Project) -> None:
    result = project.run("eval", "run", "suite.yaml", "--target", f"{project.module}:careless", "-n", "2")

    assert sorted(result.stderr.strip()) == [".", ".", "F", "F"]
    assert "refund    0/2 " in result.stdout
    assert "address   2/2 " in result.stdout
    assert project.run("eval", "run", "suite.yaml", "--quiet").stderr == ""


def test_run_ends_with_0_however_the_cases_went_unless_the_gate_is_asked(project: Project) -> None:
    careless = ("eval", "run", "suite.yaml", "--quiet", "--target", f"{project.module}:careless")

    measured = project.run(*careless)
    gated = project.run(*careless, "--gate", "--min-pass-rate", "0.9", code=1)

    assert "gate:" not in measured.output
    assert gated.output.splitlines()[-2:] == [
        "gate: failed",
        "  - the suite passes 50% of its attempts, below the minimum of 90%",
    ]
    passed = project.run("eval", "run", "suite.yaml", "--quiet", "--gate", "--min-pass-rate", "0.9")
    assert passed.output.splitlines()[-1] == "gate: passed"


def test_run_writes_the_result_the_report_and_the_notes(project: Project) -> None:
    result = project.run(
        "eval", "run", "suite.yaml", "-q", "-o", "out/result.json", "--report", "out/report.html",
        "--meta", "commit=abc123", "--meta", "model=small",
    )  # fmt: skip

    saved = SuiteResult.load(project.file("out/result.json"))
    assert (saved.suite, saved.passes, saved.runs) == ("desk", 10, 10)
    assert saved.metadata == {"commit": "abc123", "model": "small"}
    assert saved.target == "answer"
    page = project.file("out/report.html").read_text(encoding="utf-8")
    assert page.startswith("<!DOCTYPE html>")
    assert "Eval report: desk" in page
    assert "abc123" in page
    assert result.output.splitlines()[-2:] == ["wrote out/result.json", "wrote out/report.html"]


def test_run_can_be_narrowed_to_cases_and_tags(project: Project) -> None:
    by_case = project.run("eval", "run", "suite.yaml", "-q", "--case", "refund", "-n", "1")
    by_tag = project.run("eval", "run", "suite.yaml", "-q", "--tag", "account", "-n", "3")

    assert [line.split()[0] for line in by_case.output.splitlines()[1:]] == ["refund", "all"]
    assert "address   3/3 " in by_tag.output
    assert "refund" not in by_tag.output
    unknown = project.run("eval", "run", "suite.yaml", "-q", "--case", "nope", code=2)
    assert unknown.output.strip() == "Error: suite desk has no case named nope"


def test_a_tag_that_no_case_has_does_not_pass_the_gate(project: Project) -> None:
    refused = project.run("eval", "run", "suite.yaml", "--tag", "acount", "--gate", "-q", code=2)

    assert "suite desk has no case with the tag acount" in refused.output


def test_the_gate_refuses_a_result_in_which_nothing_was_tested(project: Project) -> None:
    project.file("empty.yaml").write_text(
        f"suite: empty\ntarget: {project.module}:answer\n", encoding="utf-8"
    )

    ran = project.run("eval", "run", "empty.yaml", "-q", "--out", "empty.json")
    refused = project.run("eval", "run", "empty.yaml", "-q", "--gate", code=1)
    saved = project.run("eval", "gate", "empty.json", "--min-pass-rate", "0.5", code=1)
    promoted = project.run("eval", "promote", "empty.json", "-o", "baseline.json", code=2)

    assert "gate" not in ran.output
    for result in (refused, saved):
        assert "gate: failed\n  - no case was run, so there is nothing to judge\n" in result.output
    assert "no case was run: there is nothing to make a baseline of" in promoted.output
    assert not project.file("baseline.json").exists()


def test_an_attempt_that_raises_is_an_attempt_that_could_not_be_run(project: Project) -> None:
    project.file("crash.yaml").write_text(
        f"suite: desk\ntarget: {project.module}:answer\ncases:\n  - id: boom\n    input: {{text: crash}}\n",
        encoding="utf-8",
    )

    measured = project.run("eval", "run", "crash.yaml")
    gated = project.run("eval", "run", "crash.yaml", "-q", "--gate", code=1)

    assert measured.stderr.strip() == "E"
    assert "1 attempt could not be run" in measured.stdout
    assert gated.output.splitlines()[-2:] == ["gate: failed", "  - 1 attempt could not be run"]
    assert project.run("eval", "run", "crash.yaml", "-q", "--gate", "--allow-errors").exit_code == 0


def test_the_target_can_come_from_the_suite_or_from_the_command(project: Project) -> None:
    from_python = project.run(
        "eval", "run", f"{project.module}:python_suite", "-q", "--target", f"{project.module}:answer"
    )

    assert "refund   2/2 " in from_python.output
    no_target = project.run("eval", "run", f"{project.module}:python_suite", "-q", code=2)
    assert no_target.output.strip() == (
        "Error: suite desk-in-python names no target: give --target MODULE:ATTRIBUTE"
    )


@pytest.mark.parametrize(
    ("target", "message"),
    [
        ("answer", "Error: the target must be given as module:attribute, got 'answer'"),
        (
            "no_such_module_here:answer",
            "Error: the target: cannot import no_such_module_here: No module named",
        ),
        ("{module}:nothing", "Error: the target: {module} has nothing named nothing"),
        ("{module}:not_a_target", "Error: 42 is neither a target nor a function"),
    ],
)
def test_a_target_that_cannot_be_used_ends_with_exit_code_2(
    project: Project, target: str, message: str
) -> None:
    result = project.run(
        "eval", "run", "suite.yaml", "-q", "--target", target.format(module=project.module), code=2
    )

    assert result.output.strip().startswith(message.format(module=project.module))
    assert "Traceback" not in result.output


def test_a_note_must_have_a_key_and_a_value(project: Project) -> None:
    result = project.run("eval", "run", "suite.yaml", "-q", "--meta", "abc", code=2)

    assert result.output.strip() == "Error: --meta takes KEY=VALUE, got 'abc'"


# -- baselines and the gate ------------------------------------------------------------------------


def test_promote_makes_a_baseline_and_the_gate_compares_with_it(project: Project) -> None:
    project.run("eval", "run", "suite.yaml", "-q", "-o", "good.json")
    promoted = project.run("eval", "promote", "good.json", "-o", "evals/baseline.json")
    assert promoted.output.strip() == "wrote evals/baseline.json: 10 of 10 attempts passed in 2 cases"
    baseline = Baseline.load(project.file("evals/baseline.json"))
    assert {name: (case.passes, case.runs) for name, case in baseline.cases.items()} == {
        "refund": (5, 5),
        "address": (5, 5),
    }

    same = project.run("eval", "run", "suite.yaml", "-q", "--baseline", "evals/baseline.json", "--gate")
    worse = project.run(
        "eval", "run", "suite.yaml", "-q", "--target", f"{project.module}:careless", "-o", "bad.json",
        "--baseline", "evals/baseline.json", "--gate", "--report", "bad.html", code=1,
    )  # fmt: skip

    assert same.output.splitlines()[-4:] == [
        "against the baseline evals/baseline.json:",
        "  refund   unchanged  from 5/5 to 5/5  (p = 1.000)",
        "  address  unchanged  from 5/5 to 5/5  (p = 1.000)",
        "gate: passed",
    ]
    assert worse.output.splitlines()[-7:] == [
        "wrote bad.json",
        "against the baseline evals/baseline.json:",
        "  refund   regressed  from 5/5 to 0/5  (p = 0.008)",
        "  address  unchanged  from 5/5 to 5/5  (p = 1.000)",
        "gate: failed",
        "  - refund: regressed from 5/5 to 0/5 (p = 0.008)",
        "wrote bad.html",
    ]
    page = project.file("bad.html").read_text(encoding="utf-8")
    assert "The gate failed." in page
    assert "Against the baseline" in page


def test_a_baseline_without_the_gate_is_shown_and_does_not_fail_the_command(project: Project) -> None:
    project.run("eval", "run", "suite.yaml", "-q", "-o", "good.json")
    project.run("eval", "promote", "good.json", "-o", "baseline.json")

    result = project.run(
        "eval",
        "run",
        "suite.yaml",
        "-q",
        "--target",
        f"{project.module}:careless",
        "--baseline",
        "baseline.json",
    )

    assert "  refund   regressed  from 5/5 to 0/5  (p = 0.008)" in result.output
    assert "gate:" not in result.output


def test_gate_decides_about_a_saved_result(project: Project) -> None:
    project.run("eval", "run", "suite.yaml", "-q", "-o", "good.json")
    project.run("eval", "run", "suite.yaml", "-q", "-o", "bad.json", "--target", f"{project.module}:careless")
    project.run("eval", "promote", "good.json", "-o", "baseline.json")

    passed = project.run("eval", "gate", "good.json", "--baseline", "baseline.json", "--report", "gate.html")
    failed = project.run("eval", "gate", "bad.json", "--baseline", "baseline.json", code=1)
    # With five attempts nothing is significant at this level, so the rates are compared as they are.
    untested = project.run(
        "eval", "gate", "bad.json", "--baseline", "baseline.json", "--alpha", "0.001", code=1
    )
    lenient = project.run("eval", "gate", "bad.json", "--baseline", "baseline.json", "--min-drop", "1")
    floor = project.run("eval", "gate", "bad.json", "--min-case-pass-rate", "0.5", code=1)

    assert passed.output.splitlines()[-2:] == ["gate: passed", "wrote gate.html"]
    assert "The gate passed." in project.file("gate.html").read_text(encoding="utf-8")
    assert failed.output.splitlines()[-2:] == [
        "gate: failed",
        "  - refund: regressed from 5/5 to 0/5 (p = 0.008)",
    ]
    assert "  refund   regressed  from 5/5 to 0/5  (too few attempts to test)" in untested.output
    assert untested.output.splitlines()[-2:] == [
        "gate: failed",
        "  - refund: fell from 5/5 to 0/5, and with so few attempts the pass rates are compared as they are",
    ]
    assert lenient.output.splitlines()[-1] == "gate: passed"
    assert floor.output.splitlines() == [
        "gate: failed",
        "  - refund: passes 0% of its attempts, below the minimum of 50%",
    ]


def test_a_baseline_for_another_suite_is_refused(project: Project) -> None:
    project.run("eval", "run", "suite.yaml", "-q", "-o", "good.json")
    project.run(
        "eval",
        "run",
        f"{project.module}:python_suite",
        "-q",
        "-t",
        f"{project.module}:answer",
        "-o",
        "py.json",
    )
    project.run("eval", "promote", "py.json", "-o", "other.json")

    result = project.run("eval", "gate", "good.json", "--baseline", "other.json", code=2)

    assert (
        result.output.strip() == "Error: the baseline is for suite 'desk-in-python', the result is for 'desk'"
    )


def test_a_result_with_attempts_that_could_not_run_cannot_be_promoted(project: Project) -> None:
    project.file("crash.yaml").write_text(
        f"suite: desk\ntarget: {project.module}:answer\ncases:\n  - id: boom\n    input: {{text: crash}}\n",
        encoding="utf-8",
    )
    project.run("eval", "run", "crash.yaml", "-q", "-o", "crashed.json")

    result = project.run("eval", "promote", "crashed.json", "-o", "baseline.json", code=2)

    assert "a result with errors cannot become the baseline" in result.output
    assert not project.file("baseline.json").exists()


def test_report_writes_a_page_and_never_fails_the_command(project: Project) -> None:
    project.run("eval", "run", "suite.yaml", "-q", "-o", "good.json")
    project.run("eval", "run", "suite.yaml", "-q", "-o", "bad.json", "--target", f"{project.module}:careless")
    project.run("eval", "promote", "good.json", "-o", "baseline.json")

    plain = project.run("eval", "report", "bad.json", "-o", "plain.html", "--title", "Nightly")
    compared = project.run("eval", "report", "bad.json", "-o", "compared.html", "--baseline", "baseline.json")
    gated = project.run(
        "eval", "report", "bad.json", "-o", "gated.html", "--baseline", "baseline.json", "--gate"
    )

    assert plain.output.strip() == "wrote plain.html"
    assert "<title>Nightly</title>" in project.file("plain.html").read_text(encoding="utf-8")
    assert "Against the baseline" not in project.file("plain.html").read_text(encoding="utf-8")
    assert "Against the baseline" in project.file("compared.html").read_text(encoding="utf-8")
    assert "The gate failed." not in project.file("compared.html").read_text(encoding="utf-8")
    assert "The gate failed." in project.file("gated.html").read_text(encoding="utf-8")
    assert "gate: failed" in gated.output
    assert compared.output.splitlines()[0] == "against the baseline baseline.json:"


def test_a_file_that_is_not_a_result_is_refused(project: Project) -> None:
    project.file("nothing.json").write_text('{"hello": 1}', encoding="utf-8")

    assert "nothing.json is not an eval result" in project.run("eval", "gate", "nothing.json", code=2).output
    assert "does not exist" in project.run("eval", "gate", "missing.json", code=2).output


# -- traces ----------------------------------------------------------------------------------------


def recorded(project: Project, target: str = "workflow", folder: str = "traces") -> Path:
    """Run the helpdesk workflow once and return the trace it left."""
    project.file("flow.yaml").write_text(
        'suite: flow\ncases:\n  - id: export\n    input: {text: "How do I export?"}\n    scope: acme\n',
        encoding="utf-8",
    )
    project.run(
        "eval", "run", "flow.yaml", "-q", "--target", f"{project.module}:{target}", "--clock", "simulated",
        "--traces", folder, "--save-traces", "all",
    )  # fmt: skip
    return project.file(folder) / "export.1.json"


def test_run_keeps_the_traces_it_is_asked_to_keep(project: Project) -> None:
    trace_file = recorded(project)

    trace = Trace.from_json(trace_file.read_text(encoding="utf-8"))
    assert trace.run.workflow == "helpdesk"
    assert trace.run.state["reply"] == "Use the export button."
    # Without the option, only attempts that fail leave a trace.
    project.run(
        "eval", "run", "flow.yaml", "-q", "--target", f"{project.module}:workflow", "--traces", "only-failed"
    )
    assert not project.file("only-failed").exists() or list(project.file("only-failed").iterdir()) == []


def test_trace_show_lists_the_calls_of_a_run(project: Project) -> None:
    trace_file = recorded(project)

    lines = project.run("trace", "show", trace_file).output.splitlines()

    assert lines[0].startswith("run run_")
    assert lines[0].endswith(": helpdesk 1, completed")
    assert lines[1].startswith("1 call, 1 model call, 0 tool calls, ")
    assert lines[3:] == [
        "#  node   call          status     time",
        f"1  reply  model answer  completed  0 ms  small · {lines[4].split('·')[1].strip()}",
    ]


def test_trace_view_writes_a_page(project: Project) -> None:
    trace_file = recorded(project)

    result = project.run(
        "trace", "view", trace_file, "-o", "pages/run.html", "--title", "The export question"
    )

    assert result.output.strip() == "wrote pages/run.html"
    page = project.file("pages/run.html").read_text(encoding="utf-8")
    assert "<title>The export question</title>" in page
    assert "How do I export?" in page
    assert "<script" not in page


def test_trace_diff_ends_like_diff(project: Project) -> None:
    first = recorded(project, folder="first")
    again = recorded(project, folder="again")
    changed = recorded(project, "changed_workflow", folder="changed")

    same = project.run("trace", "diff", first, again)
    different = project.run(
        "trace",
        "diff",
        first,
        changed,
        "-o",
        "diff.html",
        "--left-name",
        "before",
        "--right-name",
        "after",
        code=1,
    )

    assert same.output.strip() == "The runs made the same calls, with the same inputs and results."
    assert different.output.splitlines() == [
        "The runs differ from call 1 (reply / answer): different result.",
        "wrote diff.html",
    ]
    page = project.file("diff.html").read_text(encoding="utf-8")
    assert "first difference: different result" in page
    assert "before: " in page
    assert "Ask your admin." in page


def test_secrets_can_be_masked_on_a_page_and_in_a_copy_of_a_trace(project: Project) -> None:
    trace_file = recorded(project)
    trace = Trace.from_json(trace_file.read_text(encoding="utf-8"))
    trace.run.input["api_key"] = "sk-" + "a1B2" * 8
    trace.run.state["note"] = "write to dana@example.com"
    trace_file.write_text(trace.to_json(), encoding="utf-8")

    project.run("trace", "view", trace_file, "-o", "open.html")
    project.run("trace", "view", trace_file, "-o", "masked.html", "--redact")
    project.run("trace", "view", trace_file, "-o", "private.html", "--pii")
    project.run("trace", "redact", trace_file, "-o", "safe/trace.json")
    project.run("trace", "redact", trace_file, "-o", "safe/private.json", "--pii")

    secret = "a1B2a1B2a1B2"
    assert secret in project.file("open.html").read_text(encoding="utf-8")
    assert secret not in project.file("masked.html").read_text(encoding="utf-8")
    assert "dana@example.com" in project.file("masked.html").read_text(encoding="utf-8")
    assert "dana@example.com" not in project.file("private.html").read_text(encoding="utf-8")
    safe = Trace.from_json(project.file("safe/trace.json").read_text(encoding="utf-8"))
    assert safe.run.input["api_key"] == "[REDACTED]"
    assert safe.run.state["note"] == "write to dana@example.com"
    assert "dana@example.com" not in project.file("safe/private.json").read_text(encoding="utf-8")
    assert len(safe.events) == len(trace.events)


def test_a_file_that_is_not_a_trace_is_refused(project: Project) -> None:
    project.file("nothing.json").write_text('{"hello": 1}', encoding="utf-8")

    result = project.run("trace", "show", "nothing.json", code=2)

    assert result.output.startswith("Error: nothing.json is not a trace: ")
    assert "Traceback" not in result.output


def test_text_from_a_run_cannot_steer_the_terminal(project: Project) -> None:
    trace_file = recorded(project)
    trace = Trace.from_json(trace_file.read_text(encoding="utf-8"))
    trace.run.workflow = "help\x1b[31mdesk\x07"
    for event in trace.events:
        if event.type == "call.started":
            event.payload["name"] = "ans\x1b]0;owned\x07wer\x9b2J"
    trace_file.write_text(trace.to_json(), encoding="utf-8")

    output = project.run("trace", "show", trace_file).output

    assert "\x1b" not in output
    assert "\x07" not in output
    assert "\x9b" not in output
    assert "help [31mdesk" in output


# -- a recorded run becomes a case -----------------------------------------------------------------


def test_add_trace_makes_a_case_of_a_recorded_run(project: Project) -> None:
    trace_file = recorded(project)

    added = project.run(
        "eval", "add-trace", "regressions.yaml", trace_file, "--id", "export-question", "--tag", "recorded",
        "--description", "The export question, as it was answered in March.",
    )  # fmt: skip

    assert added.output.strip() == "added case export-question to regressions.yaml"
    suite = load_suite(project.file("regressions.yaml"))
    assert [(case.id, case.replay, case.tags) for case in suite.cases] == [
        ("export-question", "recorded", ("recorded",))
    ]
    assert project.file("traces/export-question.json").exists()
    listed = project.run("eval", "cases", "regressions.yaml").output
    assert "export-question: matches_recording  (recorded run, replay recorded; tags recorded)" in listed

    same = project.run(
        "eval", "run", "regressions.yaml", "-q", "--target", f"{project.module}:workflow", "--gate"
    )
    assert "export-question   1/1 " in same.output
    again = project.run(
        "eval", "add-trace", "regressions.yaml", trace_file, "--id", "export-question", code=2
    )
    assert again.output.strip() == "Error: suite regressions already has a case named export-question"


def test_a_recorded_case_notices_a_changed_answer_when_the_model_is_asked_again(project: Project) -> None:
    trace_file = recorded(project)
    project.run("eval", "add-trace", "regressions.yaml", trace_file, "--id", "export", "--replay", "evidence")

    changed = project.run(
        "eval",
        "run",
        "regressions.yaml",
        "-q",
        "--target",
        f"{project.module}:changed_workflow",
        "--gate",
        code=1,
    )

    assert "export   0/1 " in changed.output
    assert "matches_recording (1)" in changed.output
    assert changed.output.splitlines()[-2:] == [
        "gate: failed",
        "  - 1 of 1 attempts failed, and without a baseline or a minimum pass rate every attempt has to pass",
    ]


# -- the database and reviews by a person ----------------------------------------------------------


def _database_kinds() -> list[Any]:
    marks = [pytest.mark.postgres]
    if not os.environ.get(PG_DSN_ENV):
        marks.append(pytest.mark.skip(reason=f"{PG_DSN_ENV} is not set"))
    return [pytest.param("sqlite", id="sqlite"), pytest.param("postgres", id="postgres", marks=marks)]


@pytest.fixture(params=_database_kinds())
def database(request: pytest.FixtureRequest, tmp_path: Path) -> Iterator[list[str]]:
    """The options that name an empty database of its own: a SQLite file, or a schema in Postgres."""
    if request.param == "sqlite":
        yield ["--db", f"sqlite:///{tmp_path / 'honeyguide.db'}"]
        return
    dsn = os.environ[PG_DSN_ENV]
    schema = f"hgtest_{uuid.uuid4().hex[:12]}"
    yield ["--db", dsn, "--schema", schema]

    async def drop() -> None:
        from honeyguide.core.db import connect

        async with connect(dsn) as postgres:
            await postgres.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')

    asyncio.run(drop())


def test_db_migrate_creates_the_tables_once(project: Project, database: list[str]) -> None:
    first = project.run("db", "migrate", *database)
    again = project.run("db", "migrate", *database)
    with_crm = project.run("db", "migrate", *database, "--simulated-crm")

    assert first.output.splitlines() == [
        "applied 17 migrations:",
        "  core:1:controls",
        "  core:2:model_quality",
        "  runtime:1:runs_and_journal",
        "  runtime:2:ended_runs",
        "  actions:1:ledger_and_approvals",
        "  actions:2:approval_events",
        "  actions:3:retention",
        "  actions:4:ledger_chain",
        "  actions:5:action_writes",
        "  actions:6:same_proposals",
        "  context:1:memory",
        "  context:2:word_index",
        "  routing:1:spend",
        "  evals:1:reviews",
        "  evals:2:live_scores",
        "  server:1:webhooks",
        "  server:2:slack_messages",
        "in place: core 2, runtime 2, actions 6, context 2, routing 1, evals 2, server 2",
    ]
    assert again.output.splitlines() == [
        "the database is up to date",
        "in place: core 2, runtime 2, actions 6, context 2, routing 1, evals 2, server 2",
    ]
    assert with_crm.output.splitlines() == [
        "applied 1 migration:",
        "  simcrm:1:simulated_crm",
        "in place: core 2, runtime 2, actions 6, context 2, routing 1, evals 2, server 2, simcrm 1",
    ]


def test_the_database_can_be_named_in_the_environment(project: Project, database: list[str]) -> None:
    names = {"--db": "HONEYGUIDE_DATABASE_URL", "--schema": "HONEYGUIDE_DATABASE_SCHEMA"}
    env = {names[option]: value for option, value in zip(database[::2], database[1::2], strict=True)}

    assert project.run("db", "migrate", env=env).output.startswith("applied 17 migrations:")
    assert project.run("eval", "reviews", "list", env=env).output.strip() == "no reviews wait for a person"


def test_without_a_database_named_a_command_uses_the_file_in_the_working_folder(project: Project) -> None:
    for command in (["eval", "reviews", "list"], ["eval", "reviews", "show", "review_1"], ["runs", "list"]):
        result = project.run(*command, code=2)
        assert result.output.strip() == (
            "Error: there is no honeyguide.db in this folder: run the command where your runs are kept, "
            "give --db, or set HONEYGUIDE_DATABASE_URL"
        )
    assert not project.file("honeyguide.db").exists()

    # Setting the database up creates the file, the one Runtime.open() uses when it is given no database.
    assert project.run("db", "migrate").output.startswith("applied 17 migrations:")
    assert project.file("honeyguide.db").is_file()
    assert project.run("eval", "reviews", "list").output.strip() == "no reviews wait for a person"
    assert project.run("runs", "list").output.strip() == "no runs"


GREETER = """
import asyncio
from typing import Any

from pydantic import BaseModel

from honeyguide.core import END, START, Context, Graph
from honeyguide.runtime import Runtime


class Greeting(BaseModel):
    name: str
    text: str = ""


async def greet(ctx: Context, state: Greeting) -> dict[str, Any]:
    return {"text": f"hello {state.name}"}


graph = Graph("greet", Greeting)
graph.add_node("greet", greet)
graph.add_edge(START, "greet")
graph.add_edge("greet", END)


def build(database):
    runtime = Runtime(database)
    runtime.register(graph)
    return runtime


async def script() -> str:
    runtime = await Runtime.open()
    runtime.register(graph)
    run = await runtime.run("greet", {"name": "ada"})
    await runtime.close()
    return run.run_id
"""


def test_a_script_and_the_command_line_share_the_file_and_the_default_tenant(project: Project) -> None:
    """A script that called Runtime.open() leaves honeyguide.db, and the commands find its runs."""
    module = f"greeter_{uuid.uuid4().hex[:10]}"
    project.file(f"{module}.py").write_text(GREETER, encoding="utf-8")
    sys.path.insert(0, str(project.folder))
    try:
        script_run = asyncio.run(importlib.import_module(module).script())
        listed = project.run("runs", "list").output
        assert script_run in listed and "greet" in listed

        started = project.run(
            "run", "greet", "--input", '{"name": "linus"}', "--here", "--app", f"{module}:build"
        )
        assert "tenant     default, for cli" in started.output
        assert len(project.run("runs", "list", "--json").output.split('"run_id"')) == 3
        assert project.run("runs", "list", "--tenant", "acme").output.strip() == "no runs"
    finally:
        sys.modules.pop(module, None)


def test_a_database_url_that_cannot_be_used_is_refused(project: Project) -> None:
    wrong = project.run("db", "migrate", "--db", "mysql://localhost/x", code=2)
    assert wrong.output.strip() == (
        "Error: unsupported database URL 'mysql://localhost/x': use postgresql:// or sqlite://"
    )
    schema = project.run("db", "migrate", "--db", "sqlite:///x.db", "--schema", "evals", code=2)
    assert schema.output.strip() == "Error: --schema applies to Postgres only"


REVIEWED = """
suite: tone
runs: 2
target: {module}:answer
cases:
  - id: refund
    input: {{text: "I want a refund."}}
    expect:
      - output: {{path: kind, equals: billing}}
      - human: Is the tone right for a customer who was charged twice?
"""


def test_a_person_answers_what_a_check_asked(project: Project, database: list[str]) -> None:
    project.file("tone.yaml").write_text(REVIEWED.format(module=project.module), encoding="utf-8")
    project.run("db", "migrate", *database)

    ran = project.run("eval", "run", "tone.yaml", "-o", "tone.json", *database)

    assert ran.stderr.strip() == "??"
    assert "2 attempts wait for a review" in ran.stdout
    assert SuiteResult.load(project.file("tone.json")).pending == 2

    listed = project.run("eval", "reviews", "list", *database).output.splitlines()
    assert len(listed) == 4
    first, second = listed[0].split()[0], listed[2].split()[0]
    assert listed[0] == f"{first}  tone/refund#{listed[0].split('#')[1].split()[0]}  human"
    assert listed[1] == "    Is the tone right for a customer who was charged twice?"
    assert project.run("eval", "reviews", "list", "--suite", "other", *database).output.strip() == (
        "no reviews wait for a person"
    )

    shown = project.run("eval", "reviews", "show", first, *database).output
    assert shown.splitlines()[0] == f"review {first}"
    assert "  question: Is the tone right for a customer who was charged twice?" in shown
    assert '      "text": "I want a refund."' in shown
    assert '      "reply": "Refunded."' in shown
    assert shown.splitlines()[-1] == "  not decided yet"

    undecided = project.run("eval", "reviews", "decide", first, "--by", "dana", *database, code=2)
    assert undecided.output.strip() == "Error: say what the decision is: --pass or --fail"
    decided = project.run(
        "eval", "reviews", "decide", first, "--pass", "--by", "dana", "--reason", "Warm and short.", *database
    )
    assert decided.output.strip() == f"review {first}: passed, decided by dana"
    twice = project.run("eval", "reviews", "decide", first, "--fail", "--by", "omar", *database, code=2)
    assert twice.output.strip() == f"Error: review {first} was already decided by dana"
    assert project.run("eval", "reviews", "show", first, *database).output.splitlines()[-1] == (
        "  decided by dana: passed: Warm and short."
    )

    half = project.run("eval", "apply-reviews", "tone.json", "-o", "half.json", *database)
    assert half.output.splitlines()[0] == "1 of 2 waiting attempts were decided, 1 still waits"
    assert (
        SuiteResult.load(project.file("half.json")).passes,
        SuiteResult.load(project.file("half.json")).pending,
    ) == (1, 1)
    assert SuiteResult.load(project.file("tone.json")).pending == 2

    project.run(
        "eval", "reviews", "decide", second, "--fail", "--by", "omar", "--reason", "Too curt.", *database
    )
    done = project.run("eval", "apply-reviews", "tone.json", *database)
    assert done.output.splitlines()[0] == "2 of 2 waiting attempts were decided, 0 still wait"
    assert done.output.splitlines()[-1] == "wrote tone.json"
    final = SuiteResult.load(project.file("tone.json"))
    assert (final.passes, final.runs, final.pending) == (1, 2, 0)
    assert "human (1)" in done.output

    assert project.run("eval", "reviews", "list", *database).output.strip() == "no reviews wait for a person"
    history = project.run("eval", "reviews", "list", "--decided", *database).output
    assert "passed by dana" in history
    assert "failed by omar" in history
    gated = project.run("eval", "gate", "tone.json", "--min-pass-rate", "0.9", code=1)
    assert "the suite passes 50% of its attempts, below the minimum of 90%" in gated.output


def test_a_check_that_asks_a_person_needs_the_database(project: Project) -> None:
    project.file("tone.yaml").write_text(REVIEWED.format(module=project.module), encoding="utf-8")

    result = project.run("eval", "run", "tone.yaml", "-q", code=2)

    assert result.output.strip() == (
        "Error: suite tone has checks that ask a person, and their questions go on the review queue in the "
        "database: give --db or set HONEYGUIDE_DATABASE_URL"
    )


def test_a_check_that_asks_a_person_is_known_whatever_its_name_is(project: Project) -> None:
    text = SUITE.format(module=project.module)
    renamed = "      - human: Is the tone right?\n        name: tone\n"
    project.file("renamed.yaml").write_text(text + renamed, encoding="utf-8")
    not_a_person = "      - output: {path: kind, equals: other}\n        name: human\n"
    project.file("named.yaml").write_text(text + not_a_person, encoding="utf-8")

    refused = project.run("eval", "run", "renamed.yaml", code=2)
    ran = project.run("eval", "run", "named.yaml", "-q")

    assert "suite desk has checks that ask a person" in refused.output
    assert "all      10/10" in ran.output


def test_a_review_that_does_not_exist_is_said_to_be_missing(project: Project, database: list[str]) -> None:
    project.run("db", "migrate", *database)

    result = project.run("eval", "reviews", "show", "review_nope", *database, code=2)

    assert result.output.strip() == "Error: there is no review review_nope"
