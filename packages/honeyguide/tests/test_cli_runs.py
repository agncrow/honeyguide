"""The ``honeyguide`` command on a running application: runs, workers, approvals, kill switches, replay.

The application is the lead-assignment example, on a SQLite file per test. Every command
is a process of its own in real use, so each call here opens the database afresh.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest
from click.testing import CliRunner, Result

from honeyguide.actions import ApprovalRequest, ApprovalStatus
from honeyguide.cli.main import cli
from honeyguide.cli.ops import _describe
from honeyguide.core.actions import ActionDiff, FieldChange
from lead_assignment.__main__ import main as demo

APP = "lead_assignment.app:build_app"


@pytest.fixture
def database(tmp_path: Path) -> str:
    url = f"sqlite:///{tmp_path / 'leads.db'}"
    asyncio.run(demo(url, seed_only=True))
    return url


class Shell:
    def __init__(self, url: str) -> None:
        self.url = url
        self.runner = CliRunner()

    def __call__(
        self,
        *arguments: str,
        app: bool = True,
        code: int = 0,
        input: str | None = None,
        env: dict[str, str] | None = None,
    ) -> Result:
        env = {"HONEYGUIDE_DATABASE_URL": self.url, "HONEYGUIDE_APP": APP if app else "", **(env or {})}
        result = self.runner.invoke(cli, list(arguments), env=env, input=input)
        assert result.exit_code == code, result.output + repr(result.exception)
        return result

    def json(self, *arguments: str) -> Any:
        return json.loads(self(*arguments, "--json").output)


@pytest.fixture
def shell(database: str) -> Shell:
    return Shell(database)


def start(shell: Shell, lead_id: str, *options: str) -> dict[str, Any]:
    run: dict[str, Any] = shell.json(
        "run", "lead-assignment", "--tenant", "acme", "--input", json.dumps({"lead_id": lead_id}), *options
    )
    return run


def test_a_run_is_started_here_and_shown(shell: Shell) -> None:
    run = start(shell, "L-1001", "--here", "--tag", "source=test")

    assert run["status"] == "completed"
    assert run["result"]["owner_id"] == "ada"
    assert run["tags"]["source"] == "test"
    shown = shell("runs", "show", run["run_id"], "--tenant", "acme").output
    assert f"run {run['run_id']}: completed" in shown
    assert "workflow   lead-assignment (version 1)" in shown
    assert "model calls: 4" in shown
    listed = shell("runs", "list", "--tenant", "acme", "--status", "completed").output
    assert run["run_id"] in listed
    assert shell("runs", "list", "--tenant", "other").output == "no runs\n"


def test_starting_twice_with_one_key_gives_one_run(shell: Shell) -> None:
    first = start(shell, "L-1002", "--key", "lead:L-1002")
    again = start(shell, "L-1002", "--key", "lead:L-1002")

    assert first["status"] == "queued"
    assert again["run_id"] == first["run_id"]
    assert len(shell.json("runs", "list", "--tenant", "acme")) == 1


def test_a_worker_executes_what_is_queued(shell: Shell) -> None:
    run = start(shell, "L-1002")

    assert shell("worker", "--once").output == "executed 1 run\n"

    assert shell.json("runs", "show", run["run_id"])["status"] == "completed"
    assert shell("worker", "--once").output == "executed 0 runs\n"


def test_a_worker_sends_the_traces_of_runs_that_end_to_a_collector(shell: Shell) -> None:
    received: list[tuple[str, str | None, dict[str, Any]]] = []

    class Collector(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            body = json.loads(self.rfile.read(int(self.headers["content-length"])))
            received.append((self.path, self.headers.get("x-api-key"), body))
            self.send_response(200)
            self.send_header("content-type", "application/json")
            self.end_headers()
            self.wfile.write(b"{}")

        def log_message(self, format: str, *args: Any) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Collector)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    otel = {
        "OTEL_EXPORTER_OTLP_ENDPOINT": f"http://127.0.0.1:{server.server_port}",
        "OTEL_EXPORTER_OTLP_HEADERS": "x-api-key=collector-key",
        "OTEL_SERVICE_NAME": "lead-router",
    }
    try:
        run = start(shell, "L-1002")
        assert shell("worker", "--once", env=otel).output == "executed 1 run\n"
        assert shell("worker", "--once", env=otel).output == "executed 0 runs\n"
    finally:
        server.shutdown()
        server.server_close()

    ((path, key, body),) = received
    assert (path, key) == ("/v1/traces", "collector-key")
    (resource,) = body["resourceSpans"]
    assert resource["resource"]["attributes"] == [
        {"key": "service.name", "value": {"stringValue": "lead-router"}}
    ]
    spans = resource["scopeSpans"][0]["spans"]
    assert {span["traceId"] for span in spans} == {hashlib.sha256(run["run_id"].encode()).hexdigest()[:32]}
    wrong = shell("worker", "--once", env={**otel, "OTEL_EXPORTER_OTLP_PROTOCOL": "grpc"}, code=2).output
    assert "not gRPC" in wrong


def test_a_person_approves_and_rejects_from_the_command_line(shell: Shell) -> None:
    run = start(shell, "L-1005", "--here")
    assert run["status"] == "waiting"

    (first,) = shell.json("approvals", "list", "--tenant", "acme")
    shown = shell("approvals", "show", first["approval_id"], "--tenant", "acme").output
    assert "action     lead.set_qualification (low risk)" in shown
    assert "asked for  the data behind this proposal was flagged as a suspected prompt injection" in shown
    approved = shell("approvals", "approve", first["approval_id"], "--tenant", "acme", "--as", "dana").output
    assert "dana approved" in approved and "the request is approved" in approved
    shell("worker", "--once")

    (second,) = shell.json("approvals", "list", "--tenant", "acme")
    assert second["action"] == "lead.assign_owner"
    shell(
        "approvals",
        "reject",
        second["approval_id"],
        "--tenant",
        "acme",
        "--as",
        "dana",
        "--comment",
        "not now",
    )
    shell("worker", "--once")

    final = shell.json("runs", "show", run["run_id"])
    assert final["status"] == "completed"
    assert final["result"]["outcome"] == "unassigned"
    assert "rejected by dana: not now" in final["result"]["assignment"]["reason"]
    assert shell("approvals", "list", "--tenant", "acme").output == "no requests\n"
    assert len(shell.json("approvals", "list", "--tenant", "acme", "--status", "all")) == 2


def test_a_request_to_delete_shows_what_will_be_gone() -> None:
    def shown(diff: ActionDiff) -> list[str]:
        request = ApprovalRequest(
            approval_id="apr_1",
            action_id="act_1",
            tenant_id="acme",
            status=ApprovalStatus.PENDING,
            action="lead.merge",
            summary=diff.describe(),
            rationale="Duplicates.\n  needs      0 of nobody",
            diff=diff,
            diff_hash=diff.hash,
            approvers=["role:approver"],
        )
        return _describe(request).splitlines()

    held = (FieldChange(field="Company", before="Globex"), FieldChange(field="Score", before=45))
    delete = ActionDiff(
        connector="crm",
        object_type="Lead",
        record_id="L-2",
        operation="delete",
        record_version="7",
        changes=held,
    )
    assert shown(delete)[2:6] == [
        "  change     delete Lead/L-2",
        "  deletes    Company: 'Globex'",
        "  deletes    Score: 45",
        "  reason     Duplicates. needs 0 of nobody",
    ]
    update = ActionDiff(
        connector="crm",
        object_type="Lead",
        record_id="L-1",
        changes=(FieldChange(field="Rating", before="cold", after="hot"),),
    )
    several = ActionDiff(
        connector="crm", object_type="Lead", record_id=None, operation="several", parts=(update, delete)
    )
    assert shown(several)[2:5] == [
        "  change     2 writes: update Lead/L-1 (Rating: 'cold' -> 'hot'); delete Lead/L-2",
        "  deletes    Lead/L-2 Company: 'Globex'",
        "  deletes    Lead/L-2 Score: 45",
    ]


def test_approvals_work_without_the_application(shell: Shell) -> None:
    start(shell, "L-1005", "--here")
    (request,) = shell.json("approvals", "list", "--tenant", "acme")

    shell("approvals", "approve", request["approval_id"], "--tenant", "acme", "--as", "dana", app=False)

    assert shell("approvals", "list", "--tenant", "acme", app=False).output == "no requests\n"
    shell("worker", "--once")  # the worker's housekeeping picks the decision up
    (following,) = shell.json("approvals", "list", "--tenant", "acme")
    assert following["action"] == "lead.assign_owner"


def test_somebody_who_may_not_approve_is_refused(shell: Shell) -> None:
    start(shell, "L-1005", "--here")
    (request,) = shell.json("approvals", "list", "--tenant", "acme")

    refused = shell(
        "approvals",
        "approve",
        request["approval_id"],
        "--tenant",
        "acme",
        "--as",
        "eve",
        "--role",
        "intern",
        code=2,
    )

    assert "Error:" in refused.output
    assert len(shell.json("approvals", "list", "--tenant", "acme")) == 1


def test_a_kill_switch_stops_the_writes_it_covers(shell: Shell) -> None:
    engaged = shell(
        "kill-switch",
        "engage",
        "--action",
        "lead.assign_owner",
        "--reason",
        "rules under review",
        "--by",
        "vijay",
    )
    assert "kill switch action:lead.assign_owner is engaged" in engaged.output
    (switch,) = shell.json("kill-switch", "list")
    assert (switch["scope_key"], switch["engaged"], switch["set_by"]) == (
        "action:lead.assign_owner",
        True,
        "vijay",
    )

    blocked = start(shell, "L-1002", "--here")
    assert blocked["result"]["outcome"] == "unassigned"
    assert (
        "kill switch action:lead.assign_owner is engaged: rules under review"
        in (blocked["result"]["assignment"]["reason"])
    )

    shell("kill-switch", "release", "--action", "lead.assign_owner")
    assert start(shell, "L-1001", "--here")["result"]["owner_id"] == "ada"
    assert shell("kill-switch", "engage").output == "kill switch global is engaged: every write is refused\n"
    assert shell("kill-switch", "release").output == (
        "kill switch global is released: every write may go on\n"
    )
    assert "name one of" in shell("kill-switch", "engage", "--tenant", "acme", "--action", "x", code=2).output


def test_a_name_that_is_empty_is_not_taken_for_one_that_was_not_given(shell: Shell) -> None:
    """As in ``--tenant "$TENANT"`` when the variable is not set."""
    shell("kill-switch", "engage", "--reason", "an incident", app=False)
    run = start(shell, "L-1002")

    for command in (
        ["kill-switch", "release", "--tenant", ""],
        ["kill-switch", "engage", "--workflow", " "],
        ["runs", "cancel", run["run_id"], "--tenant", ""],
        ["run", "lead-assignment", "--tenant", "acme", "--as", ""],
        ["run", "lead-assignment", "--tenant", "acme", "--key", ""],
        ["worker", "--once", "--workflow", ""],
        ["approvals", "approve", "apr_1", "--as", ""],
        ["prune", "--older-than", "1d", "--yes", "--tenant", ""],
        ["runs", "list", "--tenant", "acme", "--db", ""],
    ):
        refused = shell(*command, code=2).output
        option = next(word for word in reversed(command) if word.startswith("--"))
        assert f"Invalid value for '{option}': the name is empty" in refused

    switch = shell("kill-switch", "list", app=False).output
    assert "global  engaged" in switch
    assert len(switch.splitlines()) == 2
    assert [entry["status"] for entry in shell.json("runs", "list", "--tenant", "acme")] == ["queued"]


def test_input_is_read_from_a_file_in_any_unicode_encoding(shell: Shell, tmp_path: Path) -> None:
    text = json.dumps({"lead_id": "L-1002"})
    for number, encoding in enumerate(("utf-8", "utf-8-sig", "utf-16")):
        file = tmp_path / f"input{number}.json"
        file.write_bytes(text.encode(encoding))
        run = shell.json("run", "lead-assignment", "--tenant", "acme", "--input", f"@{file}")
        assert run["input"] == {"lead_id": "L-1002"}

    (tmp_path / "latin.json").write_bytes('{"lead_id": "é"}'.encode("latin-1"))
    refused = shell("run", "lead-assignment", "--input", f"@{tmp_path / 'latin.json'}", code=2).output
    assert "--input is not JSON" in refused


def test_a_recorded_run_is_exported_and_replayed(shell: Shell, tmp_path: Path) -> None:
    run = start(shell, "L-1001", "--here")
    golden = tmp_path / "golden" / "L-1001.json"

    exported = shell("trace", "export", run["run_id"], "-o", str(golden), app=False)
    assert f"12 calls of run {run['run_id']}" in exported.output

    replayed = shell("replay", run["run_id"], "--out", str(tmp_path / "diff.html"))
    assert "12 calls answered from the recording, 0 made live" in replayed.output
    assert "same path and same results as the recording" in replayed.output
    assert (tmp_path / "diff.html").read_text().startswith("<!DOCTYPE html>")

    # From the file, with no database at all: the replay runs in memory.
    in_memory = CliRunner().invoke(
        cli, ["replay", str(golden), "--app", APP], env={"HONEYGUIDE_DATABASE_URL": ""}
    )
    assert in_memory.exit_code == 0, in_memory.output
    assert "same path and same results as the recording" in in_memory.output


def test_a_replay_on_the_recorded_evidence_asks_the_models_and_writes_again(
    shell: Shell, tmp_path: Path
) -> None:
    run = start(shell, "L-1001", "--here")
    golden = tmp_path / "L-1001.json"
    shell("trace", "export", run["run_id"], "-o", str(golden), app=False)

    # The writes are made again, so the replay needs the data as it was before the run:
    # a second database with the demonstration data, in which the lead has no owner yet.
    before = f"sqlite:///{tmp_path / 'before.db'}"
    asyncio.run(demo(before, seed_only=True))
    replayed = Shell(before)("replay", str(golden), "--mode", "evidence")

    # The models took another time to answer than in the recording, and the writes have
    # other ids. Neither is a difference.
    assert "6 calls answered from the recording, 6 made live" in replayed.output
    assert "same path and same results as the recording" in replayed.output

    # On the database of the recorded run the lead has its owner already, and the replay says so.
    differs = shell("replay", str(golden), "--mode", "evidence", code=1)
    assert "The runs differ from call 5 (shortlist / lead.set_qualification)" in differs.output


def test_a_replay_that_takes_another_path_ends_with_exit_code_1(shell: Shell, tmp_path: Path) -> None:
    run = start(shell, "L-1001", "--here")
    golden = tmp_path / "L-1001.json"
    shell("trace", "export", run["run_id"], "-o", str(golden))
    recorded = json.loads(golden.read_text())
    text = json.dumps(recorded).replace(
        '"employees": 5200', '"employees": 12'
    )  # the look-up answers differently
    assert text != json.dumps(recorded)
    golden.write_text(text)

    differs = CliRunner().invoke(
        cli, ["replay", str(golden), "--app", APP], env={"HONEYGUIDE_DATABASE_URL": ""}
    )

    assert differs.exit_code == 1, differs.output
    assert "replayed run" in differs.output


def test_signals_cancel_and_retry_report_what_happened(shell: Shell) -> None:
    waiting = start(shell, "L-1005", "--here")
    done = start(shell, "L-1001", "--here")

    assert (
        "was not delivered"
        in shell("signal", done["run_id"], "reviewed", "--payload", '{"ok": true}', code=1).output
    )
    assert "cannot be retried" in shell("runs", "retry", done["run_id"], code=1).output
    assert "had ended already" in shell("runs", "cancel", done["run_id"], code=1).output
    assert (
        f"run {waiting['run_id']} is cancelled"
        in shell("runs", "cancel", waiting["run_id"], "--tenant", "acme").output
    )
    assert shell.json("runs", "show", waiting["run_id"])["status"] == "cancelled"


def test_prune_shows_what_it_would_delete_asks_first_and_keeps_what_is_held(shell: Shell) -> None:
    done = start(shell, "L-1001", "--here")
    held = start(shell, "L-1002", "--here", "--tag", "legal_hold=case-7")
    waiting = start(shell, "L-1005", "--here")
    assert [run["status"] for run in (done, held, waiting)] == ["completed", "completed", "waiting"]

    preview = shell("prune", "--older-than", "0s", "--actions-older-than", "0s", "--dry-run").output
    lines = preview.splitlines()
    assert lines[0] == "would delete:"
    assert lines[1].startswith("  runs        1 that ended before ")
    assert lines[1].endswith("; 1 kept for the legal_hold tag")
    assert lines[2].startswith("  actions     2 that finished before ")
    assert lines[2].endswith(
        "with 18 stage entries and 0 approval requests; 2 kept for the legal_hold tag of their run"
    )
    assert len(lines) == 3, "this database has no webhook deliveries table"

    declined = shell("prune", "--older-than", "0s", input="n\n").output
    assert declined.rstrip().endswith("Delete them? [y/N]: n\nnothing was deleted")
    assert len(shell.json("runs", "list", "--tenant", "acme")) == 3

    deleted = shell("prune", "--older-than", "0s", "--actions-older-than", "0s", input="y\n").output
    assert "\ndeleted:\n  runs        1 that ended before " in deleted
    assert {run["run_id"] for run in shell.json("runs", "list", "--tenant", "acme")} == {
        held["run_id"],
        waiting["run_id"],
    }
    assert shell("prune", "--older-than", "0s", "--yes").output.startswith(
        "deleting:\n  runs        0 that ended"
    )
    wrong = shell("prune", "--older-than", "soon", code=2).output
    assert "'soon' is not a length of time such as 180d, 12h or 2w" in wrong


def test_mistakes_end_with_exit_code_2(shell: Shell, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    assert "not found" in shell("runs", "show", "run_nope", code=2).output
    assert "needs your application" in shell("worker", "--once", app=False, code=2).output
    assert (
        "needs your application"
        in shell("run", "lead-assignment", "--tenant", "acme", app=False, code=2).output
    )
    assert (
        "--input is not JSON"
        in shell("run", "lead-assignment", "--tenant", "acme", "--input", "{", code=2).output
    )
    assert "KEY=VALUE" in shell("run", "lead-assignment", "--tenant", "acme", "--tag", "oops", code=2).output
    bad_app = CliRunner().invoke(
        cli,
        ["worker", "--once", "--app", "lead_assignment.data:USERS"],
        env={"HONEYGUIDE_DATABASE_URL": shell.url},
    )
    assert bad_app.exit_code == 2 and "--app must name a function" in bad_app.output
    monkeypatch.chdir(tmp_path)  # a folder without honeyguide.db
    no_database = CliRunner().invoke(
        cli, ["runs", "list", "--tenant", "acme"], env={"HONEYGUIDE_DATABASE_URL": ""}
    )
    assert no_database.exit_code == 2 and "there is no honeyguide.db in this folder" in no_database.output


def test_a_result_is_recorded_for_the_router(shell: Shell, tmp_path: Path) -> None:
    suite = Path(__file__).parents[3] / "examples" / "lead-assignment" / "evals" / "lead-assignment.yaml"
    result = tmp_path / "result.json"
    shell("eval", "run", str(suite), "--runs", "1", "--quiet", "--out", str(result))

    recorded = shell("eval", "record", str(result), "--task-type", "lead_assignment").output
    assert "lead_assignment  large  6/6" in recorded and "recorded for every tenant" in recorded
    assert "lead_qualification" not in recorded

    known = shell("eval", "quality", "lead_assignment").output
    assert "large  6/6     100%" in known
    assert (
        shell("eval", "quality", "lead_qualification").output
        == "nothing is recorded for lead_qualification\n"
    )
    shell("eval", "record", str(result), "--tenant", "acme")
    assert "large  12/12" in shell("eval", "quality", "lead_assignment", "--tenant", "acme").output
    assert "large  6/6" in shell("eval", "quality", "lead_assignment", "--tenant", "other").output
