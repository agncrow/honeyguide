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
    RunStatus,
    Trace,
    stable_id,
)
from honeyguide.core import handoff as handoff_module
from honeyguide.core import state as state_module
from honeyguide.core.handoff import FORBIDDEN_HANDOFF_FIELDS, MAX_CONSTRAINED_STRING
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
    canonical = json.dumps(record["diff"], sort_keys=True, separators=(",", ":"), ensure_ascii=False)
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
