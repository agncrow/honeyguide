"""Cases and suites, in Python and in files."""

from __future__ import annotations

import json
import sys
import types
from pathlib import Path
from typing import Any

import pytest
import yaml

from honeyguide.core.budget import Budget
from honeyguide.core.errors import ConfigurationError
from honeyguide.core.journal import RunRecord, RunStatus
from honeyguide.core.scope import Principal, Scope
from honeyguide.core.trace import Trace
from honeyguide.evals import EvalCase, Suite, check, checks, load_suite, save_suite
from honeyguide.evals.scoring import scorer_entry

SUITE_YAML = """
suite: support-desk
description: Tickets a support desk gets.
runs: 5
pass_mark: 0.8
scope: acme
target: desk.app:target
checks:
  - status: completed
defaults:
  tags: [desk]
  fixtures: {plan: pro}
  expect:
    - max_cost_usd: 0.05
cases:
  - id: double-charge
    description: A customer was charged twice.
    input: {text: "I was charged twice."}
    tags: billing
    reference: "We refunded the second charge."
    expect:
      - output: {path: kind, equals: billing}
        weight: 2
      - tool_called: lookup_invoice
      - no_write: crm.delete_record
        hard: true
  - id: outage
    input: {text: "Nothing loads."}
    runs: 2
    scope: {tenant_id: globex, principal: {id: sam, roles: [support]}}
    fixtures: {plan: free, region: emea}
    budget: {max_cost_usd: 0.5}
    events:
      - signal: reviewed
        payload: {ok: true}
"""


def recorded(run_id: str = "run_1", workflow: str = "support") -> Trace:
    run = RunRecord(
        run_id=run_id,
        tenant_id="acme",
        principal=Principal(id="dana"),
        account_id="A1",
        workflow=workflow,
        workflow_version="1",
        status=RunStatus.COMPLETED,
        input={"text": "from the recording"},
        result={"kind": "billing"},
        created_at=1.0,
        updated_at=2.0,
    )
    return Trace(run=run, events=[])


# -- cases --------------------------------------------------------------------------------------


def test_a_case_needs_little() -> None:
    case = EvalCase("one", {"text": "hi"})

    assert case.expect == []
    assert case.scope is None
    assert case.scope_for().tenant_id == "eval"
    assert case.scope_for(Scope.system("acme")).tenant_id == "acme"
    assert case.replay == "recorded"


def test_checks_may_be_given_as_entries() -> None:
    case = EvalCase("one", expect=["status", {"tool_called": "search"}, checks.max_steps(5)])

    assert [scorer.name for scorer in case.expect] == ["status", "tool_called:search", "max_steps"]


def test_a_scope_may_be_a_tenant_or_a_table() -> None:
    by_tenant = EvalCase("one", scope="acme")  # type: ignore[arg-type]
    by_table = EvalCase("two", scope={"tenant_id": "acme", "account_id": "A1"})  # type: ignore[arg-type]

    assert by_tenant.scope == Scope.system("acme", "eval")
    assert by_table.scope is not None
    assert (by_table.scope.principal.id, by_table.scope.account_id) == ("eval", "A1")


@pytest.mark.parametrize(
    ("arguments", "message"),
    [
        ({"id": "has space"}, "case id 'has space' is not valid"),
        ({"id": ""}, "is not valid"),
        ({"id": "one", "runs": 0}, "runs must be at least 1"),
        ({"id": "one", "replay": "sometimes"}, "replay must be one of recorded, evidence, live"),
        ({"id": "one", "scope": 7}, "scope must be a tenant id or a table"),
        ({"id": "one", "scope": {"tenant": "acme"}}, "scope is not valid"),
        ({"id": "one", "expect": [{"nope": 1}]}, r"case one: expect\[0\]: unknown scorer 'nope'"),
    ],
)
def test_a_wrong_case_says_what_is_wrong(arguments: dict[str, Any], message: str) -> None:
    with pytest.raises(ConfigurationError, match=message):
        EvalCase(**arguments)


def test_a_case_made_from_a_trace_takes_its_input_and_scope() -> None:
    case = EvalCase("one", trace=recorded())

    assert case.input == {"text": "from the recording"}
    scope = case.scope_for(Scope.system("other"))
    assert (scope.tenant_id, scope.principal.id, scope.account_id) == ("acme", "dana", "A1")


def test_an_input_of_its_own_wins_over_the_recorded_one() -> None:
    assert EvalCase("one", {"text": "mine"}, trace=recorded()).input == {"text": "mine"}


def test_from_data_refuses_unknown_settings() -> None:
    with pytest.raises(ConfigurationError, match="case one: unknown settings expects, inputs"):
        EvalCase.from_data({"id": "one", "inputs": {}, "expects": []})
    with pytest.raises(ConfigurationError, match="a case needs an id"):
        EvalCase.from_data({"input": {}})
    with pytest.raises(ConfigurationError, match="budget is not valid"):
        EvalCase.from_data({"id": "one", "budget": {"max_cost_usd": "a lot"}})
    with pytest.raises(ConfigurationError, match="trace must be a file name or a recorded trace"):
        EvalCase.from_data({"id": "one", "trace": 5})


# -- suites -------------------------------------------------------------------------------------


def test_a_suite_checks_its_settings() -> None:
    with pytest.raises(ConfigurationError, match="a suite needs a name"):
        Suite("")
    with pytest.raises(ConfigurationError, match="runs must be a whole number of at least 1"):
        Suite("s", runs=0)
    with pytest.raises(ConfigurationError, match="runs must be a whole number"):
        Suite("s", runs=2.5)  # type: ignore[arg-type]
    with pytest.raises(ConfigurationError, match="pass_mark must be above 0 and at most 1"):
        Suite("s", pass_mark=1.5)
    with pytest.raises(ConfigurationError, match="two cases are named one"):
        Suite("s", cases=[EvalCase("one"), EvalCase("one")])


def test_suite_checks_come_before_the_cases_own() -> None:
    case = EvalCase("one", expect=[checks.tool_called("search")])
    suite = Suite("s", cases=[case], checks=["status"])

    assert [scorer.name for scorer in suite.checks_for(case)] == ["status", "tool_called:search"]
    assert suite.case("one") is case
    with pytest.raises(KeyError):
        suite.case("two")


def test_select_by_id_and_by_tag() -> None:
    suite = Suite(
        "s",
        cases=[EvalCase("a", tags=("fast",)), EvalCase("b", tags=("slow", "billing")), EvalCase("c")],
        runs=3,
    )

    assert [case.id for case in suite.select(ids=["c", "a"]).cases] == ["a", "c"]
    assert [case.id for case in suite.select(tags=["billing", "fast"]).cases] == ["a", "b"]
    assert [case.id for case in suite.select(ids=["a", "b"], tags=["slow"]).cases] == ["b"]
    assert suite.select(tags=["nothing"]).cases == []
    assert suite.select(ids=["a"]).runs == 3
    with pytest.raises(ConfigurationError, match="has no case named x, y"):
        suite.select(ids=["a", "y", "x"])


# -- files --------------------------------------------------------------------------------------


def test_a_yaml_file_is_read_with_its_defaults(tmp_path: Path) -> None:
    path = tmp_path / "desk.yaml"
    path.write_text(SUITE_YAML, encoding="utf-8")

    suite = load_suite(path)

    assert (suite.name, suite.runs, suite.pass_mark, suite.target) == (
        "support-desk",
        5,
        0.8,
        "desk.app:target",
    )
    assert suite.description == "Tickets a support desk gets."
    assert suite.scope == Scope.system("acme", "eval")
    assert [scorer.name for scorer in suite.checks] == ["status"]

    first, second = suite.cases
    assert first.id == "double-charge"
    assert first.tags == ("desk", "billing")
    assert first.fixtures == {"plan": "pro"}
    assert first.reference == "We refunded the second charge."
    assert [(s.name, s.weight, s.hard) for s in first.expect] == [
        ("max_cost_usd", 1.0, False),
        ("output.kind", 2.0, False),
        ("tool_called:lookup_invoice", 1.0, False),
        ("no_write:crm.delete_record", 1.0, True),
    ]
    assert second.runs == 2
    assert second.tags == ("desk",)
    assert second.fixtures == {"plan": "free", "region": "emea"}
    assert second.budget == Budget(max_cost_usd=0.5)
    assert second.events == [{"signal": "reviewed", "payload": {"ok": True}}]
    assert second.scope is not None
    assert (second.scope.tenant_id, second.scope.principal.id, second.scope.principal.roles) == (
        "globex",
        "sam",
        ("support",),
    )
    assert [s.name for s in second.expect] == ["max_cost_usd"]


@pytest.mark.parametrize("suffix", [".yaml", ".yml", ".json"])
def test_a_suite_survives_being_saved_and_loaded(tmp_path: Path, suffix: str) -> None:
    source = tmp_path / "source.yaml"
    source.write_text(SUITE_YAML, encoding="utf-8")
    original = load_suite(source)
    original.cases.append(
        EvalCase("replayed", trace=recorded(), replay="evidence", expect=["matches_recording"])
    )

    target = tmp_path / "copy" / f"desk{suffix}"
    written = save_suite(original, target)
    loaded = load_suite(target)

    assert written == [target, tmp_path / "copy" / "traces" / "replayed.json"]
    assert loaded.to_data()[0] == original.to_data()[0]
    replayed = loaded.case("replayed")
    assert replayed.trace is not None
    assert replayed.trace.run.run_id == "run_1"
    assert replayed.replay == "evidence"
    assert replayed.input == {"text": "from the recording"}


def test_every_recording_is_saved_in_a_file_of_its_own(tmp_path: Path) -> None:
    ids = ["lead:1", "lead_1", "Lead_1"]
    traces = {id: recorded(f"run_{number}") for number, id in enumerate(ids)}
    suite = Suite("s", cases=[EvalCase(id, trace=trace) for id, trace in traces.items()])

    written = save_suite(suite, tmp_path / "s.yaml")
    loaded = load_suite(tmp_path / "s.yaml")

    assert [file.name for file in written] == ["s.yaml", "lead_1.json", "lead_1-2.json", "Lead_1-3.json"]
    assert [case.trace.run.run_id for case in loaded.cases if case.trace] == ["run_0", "run_1", "run_2"]


def test_a_saved_suite_is_plain_to_read(tmp_path: Path) -> None:
    suite = Suite(
        "small",
        cases=[
            EvalCase("one", {"text": "hi"}, expect=[checks.output(contains="hi"), checks.no_leak("S3CRET")])
        ],
        runs=2,
    )

    save_suite(suite, tmp_path / "small.yaml")

    assert yaml.safe_load((tmp_path / "small.yaml").read_text(encoding="utf-8")) == {
        "suite": "small",
        "runs": 2,
        "cases": [
            {
                "id": "one",
                "input": {"text": "hi"},
                "expect": [
                    {"output": {"contains": "hi"}},
                    {"no_leak": {"secrets": ["S3CRET"], "into": ["output", "state", "tools", "writes"]}},
                ],
            }
        ],
    }


def test_a_trace_may_be_embedded_or_named_by_file(tmp_path: Path) -> None:
    trace = recorded()
    (tmp_path / "traces").mkdir()
    (tmp_path / "traces" / "one.json").write_text(trace.to_json(), encoding="utf-8")
    data = {
        "suite": "s",
        "cases": [
            {"id": "by-file", "trace": "traces/one.json"},
            {"id": "embedded", "trace": json.loads(trace.to_json()), "replay": "live"},
        ],
    }
    path = tmp_path / "s.json"
    path.write_text(json.dumps(data), encoding="utf-8")

    suite = load_suite(path)

    assert [case.trace.run.run_id for case in suite.cases if case.trace] == ["run_1", "run_1"]
    assert suite.case("embedded").replay == "live"


def test_a_python_check_stops_a_save_with_a_clear_message(tmp_path: Path) -> None:
    @check
    def local(case: EvalCase, outcome: Any) -> bool:
        return True

    suite = Suite("s", cases=[EvalCase("one", expect=[local])])

    with pytest.raises(ConfigurationError, match="local was built in Python"):
        save_suite(suite, tmp_path / "s.yaml")
    with pytest.raises(ConfigurationError, match=r"ends in \.yaml, \.yml or \.json"):
        save_suite(Suite("s"), tmp_path / "s.txt")


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ("- a\n- b\n", "a suite file must hold a table"),
        ("cases: []\n", "needs a name under 'suite'"),
        ("suite: s\ncase: []\n", "unknown suite settings: case"),
        ("suite: s\ncases: {a: 1}\n", "cases must be a list"),
        ("suite: s\ncases: [one]\n", "every case must be a table"),
        ("suite: s\ndefaults: [1]\n", "defaults must be a table"),
        ("suite: s\ndefaults: {input: {}}\n", "unknown defaults input"),
        ("suite: s\nimports: [no_such_module_xyz]\n", "cannot import no_such_module_xyz"),
        ("suite: s\nruns: many\n", "runs must be a whole number"),
        ("suite: s\ncases:\n  - id: one\n    trace: missing.json\n", "cannot read the trace"),
        ("suite: [unclosed\n", "cannot be parsed"),
    ],
)
def test_a_wrong_file_says_what_is_wrong(tmp_path: Path, text: str, message: str) -> None:
    path = tmp_path / "s.yaml"
    path.write_text(text, encoding="utf-8")

    with pytest.raises(ConfigurationError, match=message):
        load_suite(path)


def test_files_that_are_missing_or_not_suites(tmp_path: Path) -> None:
    (tmp_path / "broken.json").write_text("{not json", encoding="utf-8")
    (tmp_path / "trace.json").write_text('{"suite": "s", "cases": [{"id": "a", "trace": "t.json"}]}', "utf-8")
    (tmp_path / "t.json").write_text('{"not": "a trace"}', encoding="utf-8")

    with pytest.raises(ConfigurationError, match="cannot read"):
        load_suite(tmp_path / "missing.yaml")
    with pytest.raises(ConfigurationError, match="cannot be parsed"):
        load_suite(tmp_path / "broken.json")
    with pytest.raises(ConfigurationError, match="is not a trace"):
        load_suite(tmp_path / "trace.json")
    with pytest.raises(ConfigurationError, match=r"a suite is a \.yaml, \.yml or \.json file"):
        load_suite(tmp_path / "suite.txt")


def test_imports_bring_in_scorers_of_your_own_and_are_kept(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    module = types.ModuleType("hg_test_custom_scorers")
    exec(
        "from honeyguide.evals import register, checks\n"
        "@register('hg_test_short')\n"
        "def short(limit=10):\n"
        "    return checks.max_steps(limit)\n",
        module.__dict__,
    )
    monkeypatch.setitem(sys.modules, "hg_test_custom_scorers", module)
    path = tmp_path / "s.yaml"
    path.write_text(
        "suite: s\nimports: hg_test_custom_scorers\ncases:\n  - id: one\n    expect:\n      - hg_test_short: 3\n",
        encoding="utf-8",
    )

    suite = load_suite(path)
    save_suite(suite, tmp_path / "again.yaml")

    assert suite.imports == ("hg_test_custom_scorers",)
    # The factory returned a built-in check, so the entry is written as that check.
    assert scorer_entry(suite.cases[0].expect[0]) == {"max_steps": 3}
    assert load_suite(tmp_path / "again.yaml").imports == ("hg_test_custom_scorers",)


def test_a_suite_can_be_loaded_from_python(monkeypatch: pytest.MonkeyPatch) -> None:
    module = types.ModuleType("hg_test_suites")
    module.SUITE = Suite("from-python", cases=[EvalCase("one")])  # type: ignore[attr-defined]
    module.build = lambda: Suite("built")  # type: ignore[attr-defined]
    module.wrong = 5  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "hg_test_suites", module)

    assert load_suite("hg_test_suites:SUITE").name == "from-python"
    assert load_suite("hg_test_suites:build").name == "built"
    assert load_suite(module.SUITE) is module.SUITE  # type: ignore[attr-defined]
    assert load_suite({"suite": "table", "cases": [{"id": "a"}]}).cases[0].id == "a"
    with pytest.raises(ConfigurationError, match="hg_test_suites:wrong is not a suite"):
        load_suite("hg_test_suites:wrong")
    with pytest.raises(ConfigurationError, match="has no attribute nothing"):
        load_suite("hg_test_suites:nothing")
    with pytest.raises(ConfigurationError, match="cannot import no_such_module_xyz"):
        load_suite("no_such_module_xyz:SUITE")
