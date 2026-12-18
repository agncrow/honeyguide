"""Kill a worker process wherever a run can die, and let another process finish the run.

The crash tests of the packages raise an exception at a crash point inside the test
process. Here the process is really gone: the operating system closes its connections in
the middle of whatever it was doing, nothing is cleaned up, and a second process that
knows nothing of the first finds the run in the database and takes it over.

Each scenario assigns one lead with the reference application (``examples/lead-assignment``):
two agents on scripted models, a tool, memory, lookups and two governed writes to the
CRM. Wherever the first process died, this must hold afterwards:

* the run completed with the result of a run that was never disturbed;
* the CRM got each write exactly once, which its audit log and the versions of the
  record show;
* nobody was asked twice for an approval;
* no model call that the journal had recorded was made again. The one call that may be
  repeated is the call a process died in before the answer was recorded.

The processes are ``crash_worker.py``, next to this file. A scenario takes about a second
and a half, so the scenarios of one database run side by side.
"""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import uuid
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest

from honeyguide.core import RunStatus, Scope, crashpoints
from honeyguide.core.crashpoints import CRASH_EXIT_CODE
from honeyguide.core.testing import PG_DSN_ENV
from lead_assignment import WORKFLOW, build_app
from lead_assignment.data import seed

WORKER = Path(__file__).with_name("crash_worker.py")

# How often a run of lead L-1001 passes each crash point. The scenarios below kill a
# process at every one of these passes, and test_the_table_names_every_pass checks that
# there are no more.
PASSES = {
    "runtime.after_call_started": 12,  # the journal says a call began; nothing was done
    "runtime.after_call_executed": 10,  # the call was made; the journal has no answer
    "runtime.after_call_completed": 12,  # the journal has the answer; the node goes on
    "runtime.after_node_completed": 4,
    "runtime.before_superstep_commit": 4,  # every node of the step is done; no checkpoint yet
    "runtime.after_superstep_commit": 3,
    "runtime.after_action_submitted": 2,  # the write is finished; the run's journal does not know
    "actions.after_reserve": 2,  # the write holds its place under the caps; nothing was sent
    "actions.before_write": 2,  # the write is claimed; nothing was sent
    "actions.after_write": 2,  # the CRM has the write; the ledger does not know
    "actions.after_ledger_written": 2,  # the ledger knows; the write was not read back
}
WRITE_POINTS = [
    "actions.after_reserve",
    "actions.before_write",
    "actions.after_write",
    "actions.after_ledger_written",
]
# What the simulated CRM can do to a write, once.
FAULTS = ["lost_response", "dropped_request", "transient_error", "version_conflict"]


@dataclass(frozen=True)
class Scenario:
    """One lead, and where each process that works on it dies. The last process survives."""

    lead: str
    crashes: tuple[str, ...] = ()
    fault: str = ""

    def __str__(self) -> str:
        died = ",".join(self.crashes) or "undisturbed"
        return f"{self.lead}/{self.fault}/{died}" if self.fault else f"{self.lead}/{died}"


@dataclass
class Ran:
    """What the processes of a scenario did."""

    exits: list[int]
    """The exit code of each process, in order."""
    report: dict[str, Any] | None
    """The report of the last process."""
    made: list[dict[str, Any]]
    """Every call that reached the model gateway, in any of the processes."""
    output: str
    """What the processes printed, for the message of a failed assertion."""


@dataclass
class Farm:
    """Runs scenarios in worker processes, each scenario on a database of its own."""

    folder: Path
    wanted: dict[str, set[Scenario]]
    results: dict[tuple[str, Scenario], Ran] = field(default_factory=dict)
    schemas: list[str] = field(default_factory=list)

    def result(self, kind: str, scenario: Scenario) -> Ran:
        if (kind, scenario) not in self.results:
            # The first question about a database runs everything that will be asked about it.
            batch = sorted({scenario, *self.wanted.get(kind, ())}, key=str)
            with ThreadPoolExecutor(max_workers=max(2, min(8, os.cpu_count() or 2))) as pool:
                for done, ran in zip(batch, pool.map(lambda one: self._run(kind, one), batch), strict=True):
                    self.results[kind, done] = ran
        return self.results[kind, scenario]

    def _run(self, kind: str, scenario: Scenario) -> Ran:
        name = uuid.uuid4().hex[:12]
        if kind == "postgres":
            url, schema = os.environ[PG_DSN_ENV], f"hgcrash_{name}"
            self.schemas.append(schema)
        else:
            url, schema = f"sqlite:///{self.folder / name}.db", ""
        calls = self.folder / f"{name}.calls"
        command = [sys.executable, str(WORKER), url, schema, scenario.lead, str(calls), scenario.fault]
        environment = {key: value for key, value in os.environ.items() if key != "HONEYGUIDE_CRASHPOINT"}

        exits: list[int] = []
        output: list[str] = []
        stdout = ""
        for crash in (*scenario.crashes, None):
            process = subprocess.run(
                command,
                env=environment if crash is None else {**environment, "HONEYGUIDE_CRASHPOINT": crash},
                capture_output=True,
                text=True,
                timeout=150,
                check=False,
            )
            exits.append(process.returncode)
            stdout = process.stdout
            output.append(f"--- dies at {crash}: exit {process.returncode}\n{process.stdout}{process.stderr}")
            if crash is not None and process.returncode != CRASH_EXIT_CODE:
                break  # it did not die where it should have: the scenario is not what it says
        report = None
        if exits[-1] == 0 and stdout.strip():
            report = json.loads(stdout.strip().splitlines()[-1])
        made = [json.loads(line) for line in calls.read_text().splitlines()] if calls.exists() else []
        return Ran(exits=exits, report=report, made=made, output="\n".join(output))

    def close(self) -> None:
        if self.schemas:
            asyncio.run(_drop(self.schemas))


async def _drop(schemas: list[str]) -> None:
    from honeyguide.core.db.postgres import PostgresDatabase

    database = PostgresDatabase(os.environ[PG_DSN_ENV])
    await database.open()
    try:
        for schema in schemas:
            await database.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')
    finally:
        await database.close()


@pytest.fixture(scope="module")
def farm(request: pytest.FixtureRequest, tmp_path_factory: pytest.TempPathFactory) -> Iterator[Farm]:
    """The scenarios of the selected tests, run when the first of them asks."""
    wanted: dict[str, set[Scenario]] = {}
    for item in request.session.items:
        parameters = getattr(getattr(item, "callspec", None), "params", {})
        kind, scenario = parameters.get("kind"), parameters.get("scenario")
        if not isinstance(scenario, Scenario) or (kind == "postgres" and not os.environ.get(PG_DSN_ENV)):
            continue
        wanted.setdefault(kind, set()).update({scenario, Scenario(scenario.lead)})
    farm = Farm(folder=tmp_path_factory.mktemp("crashes"), wanted=wanted)
    yield farm
    farm.close()


KINDS = [
    pytest.param("sqlite", id="sqlite"),
    pytest.param(
        "postgres",
        id="postgres",
        marks=[
            pytest.mark.postgres,
            pytest.mark.skipif(not os.environ.get(PG_DSN_ENV), reason=f"{PG_DSN_ENV} is not set"),
        ],
    ),
]


def repeated_model_calls(scenario: Scenario, undisturbed: dict[str, Any]) -> int:
    """How many model calls a scenario may make twice: those a process died in after the
    model had answered and before the journal had the answer."""
    crash = scenario.crashes[0] if scenario.crashes else ""
    point, _, pass_number = crash.partition(":")
    if point != "runtime.after_call_executed":
        return 0
    # Writes go through the action plane and do not pass this crash point.
    executed = [kind for kind, _name, _status in undisturbed["calls"] if kind != "action"]
    return 1 if executed[int(pass_number or 1) - 1] == "model" else 0


def check(farm: Farm, kind: str, scenario: Scenario) -> Ran:
    """The assertions every scenario shares."""
    ran = farm.result(kind, scenario)
    undisturbed = farm.result(kind, Scenario(scenario.lead))
    assert undisturbed.exits == [0], undisturbed.output
    assert undisturbed.report is not None
    assert undisturbed.report["status"] == "completed", undisturbed.output

    # Every process died where the scenario says, and the last one finished the run.
    assert ran.exits == [CRASH_EXIT_CODE] * len(scenario.crashes) + [0], ran.output
    assert ran.report is not None

    # The same result, the same record in the CRM, each write once, each approval once.
    for part in ("status", "state", "node_path", "calls", "actions", "approvals", "writes", "lead"):
        assert ran.report[part] == undisturbed.report[part], f"{part} differs\n{ran.output}"

    # The journal holds each model call once, and the models were not asked more often
    # than that, except for a call that a process died in.
    journaled = [call for call in ran.report["calls"] if call[0] == "model"]
    assert len(undisturbed.made) == len(journaled)
    assert len(ran.made) == len(journaled) + repeated_model_calls(scenario, undisturbed.report)
    return ran


EVERY_PLACE = [
    Scenario("L-1001", (f"{point}:{pass_number}",))
    for point, passes in PASSES.items()
    for pass_number in range(1, passes + 1)
]


@pytest.mark.crash
@pytest.mark.parametrize("scenario", EVERY_PLACE, ids=str)
@pytest.mark.parametrize("kind", KINDS)
def test_a_process_killed_anywhere_in_a_run_is_replaced_and_each_write_happens_once(
    farm: Farm, kind: str, scenario: Scenario
) -> None:
    ran = check(farm, kind, scenario)
    assert ran.report is not None
    assert [write[4:] for write in ran.report["writes"]] == [[1, 2], [2, 3]]  # versions before and after


# Lead L-1005 carries an instruction in its web form. Both of its writes wait for a person,
# so the run parks twice and a process dies after an approval was given.
AFTER_AN_APPROVAL = [
    Scenario("L-1005", (f"{point}:{pass_number}",)) for point in WRITE_POINTS for pass_number in (1, 2)
] + [Scenario("L-1005", (f"runtime.after_action_submitted:{pass_number}",)) for pass_number in (1, 2, 3, 4)]


@pytest.mark.crash
@pytest.mark.parametrize("scenario", AFTER_AN_APPROVAL, ids=str)
@pytest.mark.parametrize("kind", KINDS)
def test_a_process_killed_around_an_approved_write_does_not_ask_or_write_twice(
    farm: Farm, kind: str, scenario: Scenario
) -> None:
    ran = check(farm, kind, scenario)
    assert ran.report is not None
    assert ran.report["approvals"] == [
        ["lead.assign_owner", "approved"],
        ["lead.set_qualification", "approved"],
    ]
    assert len(ran.report["writes"]) == 2


# The target misbehaves on the first write, and the worker dies around that write as well.
WITH_A_FAULT = [
    Scenario("L-1001", (crash,), fault=fault)
    for fault in FAULTS
    for crash in ("actions.before_write", "actions.after_write", "runtime.after_action_submitted")
]


@pytest.mark.crash
@pytest.mark.parametrize("scenario", WITH_A_FAULT, ids=str)
@pytest.mark.parametrize("kind", KINDS)
def test_a_failing_target_and_a_dying_worker_together_still_give_one_write(
    farm: Farm, kind: str, scenario: Scenario
) -> None:
    ran = check(farm, kind, scenario)
    assert ran.report is not None
    assert ran.report["faults_waiting"] == []  # the target did misbehave


# One process after another dies, each a little further into the run.
KEEPS_DYING = Scenario(
    "L-1001",
    (
        "runtime.after_call_executed:2",  # in the first model call
        "actions.before_write",  # the first write is claimed
        "actions.after_write",  # the first write is in the CRM
        "runtime.after_action_submitted",  # the first write is finished
        "runtime.before_superstep_commit",  # the step that made it is not saved
        "actions.after_ledger_written",  # the second write is in the CRM and in the ledger
        "runtime.after_node_completed",  # the node that made it is done
    ),
)


@pytest.mark.crash
@pytest.mark.parametrize("scenario", [KEEPS_DYING], ids=["seven-deaths"])
@pytest.mark.parametrize("kind", KINDS)
def test_a_run_whose_workers_keep_dying_still_writes_once(farm: Farm, kind: str, scenario: Scenario) -> None:
    ran = check(farm, kind, scenario)
    assert len({call["pid"] for call in ran.made}) >= 2  # more than one process asked a model


@pytest.mark.crash
async def test_the_table_names_every_pass() -> None:
    """A run of the lead passes no crash point more often than ``PASSES`` says. That each
    listed pass is reached is shown by the scenarios, whose processes die there."""
    beyond: list[str] = []
    for point, passes in PASSES.items():
        crashpoints.arm(point, on_hit=passes + 1, action=beyond.append)
    app = await build_app("sqlite://")
    try:
        await seed(app.crm, app.memory, "acme")
        run = await app.runtime.run(WORKFLOW, {"lead_id": "L-1001"}, scope=Scope.system("acme"))
        assert run.status is RunStatus.COMPLETED
    finally:
        await app.close()
    assert beyond == []
