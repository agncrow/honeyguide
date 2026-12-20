"""The RFCs in ``docs/rfcs`` describe contracts. These tests keep them true.

Every example record is validated against the model it illustrates, and has to show that
model completely. Every status, state, event type and call kind in the code has to be
named in the RFC that defines it, so a new one cannot be added without documenting it.
"""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from typing import Any

import pytest
from pydantic import BaseModel

from honeyguide.actions import ActionRecord, ActionState, ApprovalRequest, ApprovalStatus
from honeyguide.core import (
    ACTION_SCHEMA_VERSION,
    TRACE_SCHEMA_VERSION,
    ActionProposal,
    ActionResult,
    ActionStatus,
    CallKind,
    EventType,
    HandoffEnvelope,
    ModelRequest,
    ModelResponse,
    RunStatus,
    Trace,
    stable_id,
)
from honeyguide.core import handoff as handoff_module
from honeyguide.core import state as state_module
from honeyguide.core.handoff import FORBIDDEN_HANDOFF_FIELDS, MAX_CONSTRAINED_STRING
from honeyguide.core.testing import FakeClock, ScriptedModel
from honeyguide.evals import (
    AttemptResult,
    Baseline,
    BaselineCase,
    CaseComparison,
    CaseResult,
    ModelTarget,
    ModelUse,
    Score,
    SuiteResult,
    Usage,
    gate,
    load_suite,
    promote,
    run_suite,
)
from honeyguide.evals import case as case_module
from honeyguide.runtime.store import Checkpoint

ROOT = Path(__file__).resolve().parent.parent
RFCS = ROOT / "docs" / "rfcs"
EXAMPLES = RFCS / "examples"

MODELS: dict[str, type[BaseModel]] = {
    "action-proposal.json": ActionProposal,
    "action-record.json": ActionRecord,
    "action-result.json": ActionResult,
    "approval-request.json": ApprovalRequest,
    "checkpoint.json": Checkpoint,
    "eval-baseline.json": Baseline,
    "eval-result.json": SuiteResult,
    "handoff-envelope.json": HandoffEnvelope,
    "trace.json": Trace,
}


def rfc(prefix: str) -> str:
    (path,) = RFCS.glob(f"{prefix}-*.md")
    return path.read_text()


def load(name: str) -> Any:
    return json.loads((EXAMPLES / name).read_text())


def named(text: str) -> set[str]:
    """Everything the text names in backticks."""
    return set(re.findall(r"`([^`\n]+)`", text))


def test_every_example_has_a_model_and_is_used() -> None:
    files = {path.name for path in EXAMPLES.glob("*.json")}
    assert files == set(MODELS)
    pages = "\n".join(path.read_text() for path in RFCS.glob("*.md"))
    for name in files:
        assert f'"docs/rfcs/examples/{name}"' in pages, f"{name} is not shown in any RFC"


@pytest.mark.parametrize("name", sorted(MODELS))
def test_an_example_is_a_complete_record_of_its_model(name: str) -> None:
    data = load(name)
    record = MODELS[name].model_validate(data)
    # The example shows every field the model has today, with the values the model would write.
    assert record.model_dump(mode="json") == data


def test_the_schema_versions() -> None:
    assert ACTION_SCHEMA_VERSION == "honeyguide.action/v1"
    assert TRACE_SCHEMA_VERSION == "honeyguide.trace/v1"
    assert f"`{ACTION_SCHEMA_VERSION}`" in rfc("0001")
    assert f"`{TRACE_SCHEMA_VERSION}`" in rfc("0004")
    index = (RFCS / "index.md").read_text()
    assert ACTION_SCHEMA_VERSION in index
    assert TRACE_SCHEMA_VERSION in index
    assert load("action-proposal.json")["schema_version"] == ACTION_SCHEMA_VERSION
    assert load("trace.json")["schema_version"] == TRACE_SCHEMA_VERSION
    for model in (SuiteResult, Baseline):
        version = model.model_fields["schema_version"].default
        assert version.startswith("honeyguide.eval-") and version.endswith("/v1")
        assert f"`{version}`" in rfc("0005")
        assert version in index


def test_the_action_rfc_names_every_status_state_and_stage() -> None:
    names = named(rfc("0001"))
    assert {status.value for status in ActionStatus} <= names
    assert {state.value for state in ActionState} <= names
    assert {status.value for status in ApprovalStatus} <= names
    plane = (
        ROOT / "packages" / "honeyguide-actions" / "src" / "honeyguide" / "actions" / "plane.py"
    ).read_text()
    stages = set(re.findall(r'stage="([a-z_]+)"', plane)) | set(
        re.findall(r'note\(\s*\w+(?:\.\w+)*,\s*"([a-z_]+)"', plane)
    )
    assert {"reconciled", "reopened", "resolved", "compensated"} <= stages  # the patterns still find them
    assert stages <= names


def test_the_action_rfc_says_which_statuses_are_final() -> None:
    table = rfc("0001").split("`status` is one of:", 1)[1].split("Rules:", 1)[0]
    rows = re.findall(r"^\| `([a-z_]+)` \| (yes|no) \|", table, flags=re.M)
    assert {name for name, _ in rows} == {status.value for status in ActionStatus}
    for name, final in rows:
        assert ActionStatus(name).terminal is (final == "yes"), name


def test_the_ledger_states_map_to_the_statuses_the_rfc_gives() -> None:
    table = rfc("0001").split("## States in the ledger", 1)[1].split("The other twelve states", 1)[0]
    rows = re.findall(r"^\| `([a-z_]+)` \| [^|]+ \| `([a-z_]+)` \|", table, flags=re.M)
    working = {state for state in ActionState if not state.terminal}
    assert {name for name, _ in rows} == {state.value for state in working}
    for name, status in rows:
        assert ActionState(name).status.value == status
    final = [state for state in ActionState if state.terminal]
    assert len(final) == 12
    assert all(state.status.value == state.value for state in final)


def test_the_diff_hash_is_the_sha256_of_the_canonical_json() -> None:
    record = load("action-record.json")
    # A diff without parts is hashed without the key, as the RFC says.
    assert record["diff"]["parts"] == []
    hashed = {key: value for key, value in record["diff"].items() if key != "parts"}
    canonical = json.dumps(hashed, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    assert hashlib.sha256(canonical.encode()).hexdigest() == record["diff_hash"]
    diff = ActionRecord.model_validate(record).diff
    assert diff is not None
    assert diff.hash == record["diff_hash"]


def test_the_action_id_comes_from_the_run_the_visit_and_the_call() -> None:
    record = load("action-record.json")
    origin = record["origin"]
    assert record["action_id"] == stable_id("act", origin["run_id"], origin["visit"], str(origin["call_seq"]))
    assert record["idempotency_key"] == record["action_id"]
    assert load("action-result.json")["action_id"] == record["action_id"]


def test_the_handoff_rfc_gives_the_limits_of_a_constrained_handoff() -> None:
    text = rfc("0002")
    assert named(text) >= handoff_module._CONSTRAINED_FORMATS
    assert "`MAX_CONSTRAINED_STRING`" in text
    assert f"`maxLength` of at most {MAX_CONSTRAINED_STRING}" in text
    guide = " ".join((ROOT / "docs" / "guides" / "agents.md").read_text().split())
    assert f"`max_length` of at most {MAX_CONSTRAINED_STRING}" in guide


def test_the_handoff_rfc_names_the_fields_a_handoff_may_not_have() -> None:
    assert named(rfc("0002")) >= FORBIDDEN_HANDOFF_FIELDS
    envelope = HandoffEnvelope.model_validate(load("handoff-envelope.json"))
    assert set(load("handoff-envelope.json")) <= named(rfc("0002"))
    assert envelope.schema_name.endswith("QualifiedLead")


def test_the_state_rfc_names_every_reducer_and_checkpoint_field() -> None:
    names = named(rfc("0003"))
    reducers = {
        value.name for value in vars(state_module).values() if isinstance(value, state_module.Reducer)
    }
    assert reducers == {"append", "union", "add", "merge_dict", "keep_last"}
    assert reducers <= names
    assert set(Checkpoint.model_fields) <= names


def test_the_trace_rfc_names_every_event_type_call_kind_and_run_status() -> None:
    text = rfc("0004")
    names = named(text)
    assert {event.value for event in EventType} <= names
    assert {kind.value for kind in CallKind} <= names
    assert {status.value for status in RunStatus} <= names
    final = text.split("The last five are final.", 1)[0].rsplit("|", 1)[-1]
    listed = re.findall(r"`([a-z]+)`", final)
    assert [RunStatus(name).terminal for name in listed] == [False] * 3 + [True] * 5


def test_the_trace_rfc_lists_the_payload_keys_of_the_example() -> None:
    """Every payload key in the example trace is named in the RFC's row for that event type."""
    text = rfc("0004")
    rows = dict(re.findall(r"^\| `([a-z_.]+)` \| (.+) \|$", text, flags=re.M))
    for event in load("trace.json")["events"]:
        row = rows[event["type"]]
        if event["type"] == "action.stage":
            assert {"call", "action_id", "stage", "state"} <= set(event["payload"])
            continue
        if event["type"] == "call.started" and event["payload"]["kind"] == "action":
            # An action call adds what the proposal was based on.
            event["payload"].pop("action_id")
            event["payload"].pop("provenance")
        assert set(event["payload"]) <= named(row), event["type"]


def test_the_example_trace_reads_as_the_rfc_says() -> None:
    trace = Trace.model_validate(load("trace.json"))
    assert [event.seq for event in trace.events] == list(range(1, len(trace.events) + 1))
    assert trace.node_path() == ["qualify", "assign"]
    assert trace.trajectory() == ["qualify/lookup:crm:Lead", "assign/action:lead.assign_owner"]
    (handoff,) = trace.handoffs()
    assert handoff == load("handoff-envelope.json")
    (action,) = trace.actions()
    assert action.model_dump(mode="json") == load("action-result.json")
    assert [event.payload["stage"] for event in trace.action_stages()] == [
        "proposed",
        "validated",
        "previewed",
        "decided",
        "ready",
        "reserved",
        "executing",
        "written",
        "verified",
    ]
    # Every call has a hash of its input, and the hash is of the canonical JSON.
    for call in trace.calls():
        canonical = json.dumps(call.input, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        assert hashlib.sha256(canonical.encode()).hexdigest() == call.input_hash


# -- RFC 0005: the evaluation records -------------------------------------------------------------


def sorter(request: ModelRequest) -> ModelResponse:
    """The model of the example: every ticket with the word invoice is a billing question."""
    text = request.messages[-1].text().lower()
    return ModelResponse(content="billing" if "charged" in text or "invoice" in text else "other")


def without_times(result: dict[str, Any]) -> dict[str, Any]:
    """A result without what is different every time it is measured."""
    result = json.loads(json.dumps(result))
    result["started_at"] = result["finished_at"] = 0.0
    for case in result["cases"]:
        for attempt in case["attempts"]:
            attempt["latency_ms"] = 0.0
            for use in attempt["model_use"].values():
                use["latency_ms"] = 0.0
    return result


async def test_the_example_result_is_what_a_run_of_the_example_suite_writes() -> None:
    suite = load_suite(EXAMPLES / "eval-suite.yaml")
    model = ScriptedModel(sorter, model="small-model", cost_per_call_usd=0.0004)
    target = ModelTarget(model, task_type="ticket_kind")

    result = await run_suite(suite, target, clock=FakeClock, metadata={"commit": "4f2c9d1"})

    assert without_times(result.model_dump(mode="json")) == without_times(load("eval-result.json"))


def test_the_example_baseline_is_the_example_result_promoted() -> None:
    result = SuiteResult.load(EXAMPLES / "eval-result.json")
    stored = load("eval-baseline.json")

    assert promote(result, created_at=stored["created_at"]).model_dump(mode="json") == stored
    # The baseline holds a case that fails, and the gate does not object to the result it came from.
    assert stored["cases"]["invoice-download"]["passes"] == 0
    assert gate(result, Baseline.load(EXAMPLES / "eval-baseline.json")).passed


def test_the_example_result_reads_as_the_rfc_says() -> None:
    result = SuiteResult.load(EXAMPLES / "eval-result.json")
    failing = result.case("invoice-download")

    # Rule 1: runs and passes are counted from the attempts.
    assert (failing.runs, failing.passes) == (2, 0)
    assert (result.runs, result.passes) == (4, 2)
    # Rules 2 and 3: the hard check is not weighed, and 2 of 5 is below the pass mark of 0.75.
    attempt = failing.attempts[0]
    weighed = [score for score in attempt.scores if not score.hard]
    mean = sum(score.weight * score.value for score in weighed) / sum(score.weight for score in weighed)
    assert attempt.score == pytest.approx(mean) == pytest.approx(0.4)
    assert attempt.passed is False and not attempt.hard_failed
    # Rule 5 of the suite file: the suite's checks, then the defaults, then the case's own.
    assert [score.name for score in attempt.scores] == ["status", "a-known-kind", "max_tokens", "output"]
    assert failing.tags == ["tickets", "ambiguous"]


def test_the_eval_rfc_names_every_key_and_field() -> None:
    text = rfc("0005")
    names = named(text)
    assert names >= case_module._SUITE_KEYS
    assert names >= case_module._CASE_KEYS
    assert names >= case_module._DEFAULT_KEYS
    assert set(case_module._REPLAY_MODES) <= names
    for model in (SuiteResult, CaseResult, AttemptResult, Score, Usage, ModelUse, Baseline, BaselineCase):
        assert set(model.model_fields) <= names, model.__name__
    verdicts = CaseComparison.model_fields["verdict"].annotation
    assert set(verdicts.__args__) <= names
    assert '"docs/rfcs/examples/eval-suite.yaml"' in text
    # The guide lists the same keys.
    guide = named((ROOT / "docs" / "guides" / "evals.md").read_text())
    assert case_module._SUITE_KEYS - {"name"} <= guide
    assert guide >= case_module._CASE_KEYS
