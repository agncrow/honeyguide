"""Kill a worker in the middle of a refund, and watch another worker finish the job.

Install Honeyguide and run the script::

    pip install honeyguide
    python crash_demo.py

A support agent reads a ticket, looks up the order and refunds the duplicate charge
through a payments API. Two worker processes share one journal, kept in a SQLite file.

Worker 1 is killed with SIGKILL at the worst moment: the payments API has made the
refund, and its answer has not reached the worker yet. Nothing on the worker's side knows
that the money moved.

Worker 2 takes the run over once worker 1's lease has expired. The triage is in the
journal, so it does not call the model again. The refund's outcome is unknown, so it does
not send the refund again either: it asks the payments API whether a refund with this
action's idempotency key exists, finds it, and finishes the run.

The model is scripted, so the demo runs offline and needs no API key. Leases and claims
are shortened to a few seconds so that the demo is quick; the defaults are 30 seconds.
"""

from __future__ import annotations

import asyncio
import os
import subprocess
import sys
import tempfile
import time
from collections import Counter
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from pydantic import BaseModel

from honeyguide.actions import ActionPlane, ActionRegistry, PlaneSettings, SimulatedCrm, Write
from honeyguide.core import (
    END,
    START,
    Agent,
    Context,
    FieldSpec,
    Graph,
    JournalEvent,
    ModelResponse,
    ObjectSpec,
    Scope,
    WriteReceipt,
    __version__,
    step,
)
from honeyguide.core.db import connect
from honeyguide.core.testing import ScriptedModel, tool_call
from honeyguide.runtime import Runtime, RuntimeSettings

SCOPE = Scope.system("acme")
TICKET = "I was charged twice for order A-100."

# -- The application: a refund desk ------------------------------------------------------------


# --8<-- [start:app]
class Triage(BaseModel):
    order_id: str
    refund: float
    reply: str


class Desk(BaseModel):
    ticket: str
    triage: Triage | None = None
    refunded: bool = False
    replied: bool = False


async def order_status(order_id: str) -> dict[str, Any]:
    """Look up an order in the shop."""
    return {"order_id": order_id, "status": "charged twice", "amount": 42.50}


triage = Agent(
    "triage",
    instructions="Read the ticket. Look up the order, then decide the refund and write the reply.",
    tools=[order_status],
    output_type=Triage,
    output_key="triage",
)

actions = ActionRegistry()


class RefundParams(BaseModel):
    order_id: str
    amount: float


@actions.action("payments.refund", connector="payments", object_type="Refund")
def refund_order(p: RefundParams) -> Write:
    """Refund an amount to the customer who paid for an order."""
    return Write.create({"OrderId": p.order_id, "Amount": p.amount})


async def refund(ctx: Context, state: Desk) -> dict[str, Any]:
    assert state.triage is not None
    result = await ctx.propose(
        "payments.refund", {"order_id": state.triage.order_id, "amount": state.triage.refund}
    )
    return {"refunded": result.ok}


@step
async def send_email(text: str) -> str:
    return "sent"  # call the mail service here


async def reply(ctx: Context, state: Desk) -> dict[str, Any]:
    assert state.triage is not None
    await send_email(ctx, state.triage.reply)
    return {"replied": True}


def refund_desk() -> Graph[Desk]:
    graph = Graph("refund_desk", Desk)
    graph.add_node(triage)
    graph.add_node("refund", refund)
    graph.add_node("reply", reply)
    graph.add_edge(START, "triage")
    graph.add_edge("triage", "refund")
    graph.add_edge("refund", "reply")
    graph.add_edge("reply", END)
    return graph


def scripted_model() -> ScriptedModel:
    """The answers a real model would give: look the order up, then decide."""
    return ScriptedModel(
        [
            ModelResponse(tool_calls=[tool_call("order_status", {"order_id": "A-100"})]),
            {"order_id": "A-100", "refund": 42.50, "reply": "Sorry! We refunded the second charge."},
        ]
    )


# --8<-- [end:app]


# -- The payments API and the runtime ------------------------------------------------------------


class PaymentsApi(SimulatedCrm):
    """A simulated payments API. It makes a refund at once and answers two seconds later."""

    async def create(
        self,
        scope: Scope,
        object_type: str,
        fields: Mapping[str, Any],
        *,
        record_id: str | None = None,
        idempotency_key: str | None = None,
    ) -> WriteReceipt:
        receipt = await super().create(
            scope, object_type, fields, record_id=record_id, idempotency_key=idempotency_key
        )
        await asyncio.sleep(2.0)  # the refund is made; the answer is still on its way
        return receipt


REFUND = ObjectSpec.of(
    "Refund",
    FieldSpec(name="OrderId", writable=True, required=True),
    FieldSpec(name="Amount", type="number", writable=True, required=True),
)


# --8<-- [start:runtime]
async def open_runtime(workdir: Path) -> tuple[Runtime, PaymentsApi]:
    db = connect(f"sqlite:///{workdir / 'honeyguide.db'}")
    await db.open()
    payments = PaymentsApi(db, name="payments", objects={"Refund": REFUND})
    plane = ActionPlane(
        db,
        registry=actions,
        connectors={"payments": payments},
        settings=PlaneSettings(claim_seconds=3.0, write_timeout=2.5),
    )
    runtime = Runtime(
        db,
        model=scripted_model(),
        actions=plane,
        settings=RuntimeSettings(lease_seconds=2.0, heartbeat_seconds=0.5),
    )
    plane.connect(runtime)
    await runtime.migrate()
    await plane.migrate()
    await payments.migrate()
    runtime.register(refund_desk())
    return runtime, payments


async def work(workdir: Path, name: str, run_id: str) -> None:
    """A worker process: claim runs from the database and execute them."""
    runtime, _ = await open_runtime(workdir)
    worker = runtime.worker(owner=name, poll_interval=0.2)
    running = asyncio.create_task(worker.run())
    await runtime.wait(run_id)  # worker 1 never gets past this line
    worker.request_stop()
    await running
    await runtime.close()


# --8<-- [end:runtime]


# -- The demo: start the workers, kill one, and tell the story from the journal ----------------


def use_color() -> bool:
    if not sys.stdout.isatty() or "NO_COLOR" in os.environ:
        return False
    return os.name != "nt" or "WT_SESSION" in os.environ  # Windows Terminal understands colors


COLOR = use_color()
STYLES = {"worker 1": "36", "worker 2": "32", "payments": "33", "kill": "1;31", "dim": "2", "bold": "1"}
ENDED = {"run.completed", "run.failed", "run.escalated", "run.stopped", "run.cancelled"}


def line(text: str = "", style: str | None = None) -> None:
    if COLOR and style is not None:
        text = f"\033[{STYLES[style]}m{text}\033[0m"
    print(text, flush=True)


def say(who: str, text: str) -> None:
    label = f"{who:<9}"
    line(f"\033[{STYLES[who]}m{label}\033[0m {text}" if COLOR else f"{label} {text}")


class Demo:
    def __init__(self, runtime: Runtime, payments: PaymentsApi, workdir: Path) -> None:
        self.runtime = runtime
        self.payments = payments
        self.workdir = workdir
        self.cursor = 0
        self.refunds_seen = 0
        self.owner = ""
        self.resumed = False
        self.finished = False
        self.calls: dict[tuple[str | None, int], str] = {}
        self.model_calls: Counter[str] = Counter()

    async def show(self) -> None:
        run = await self.runtime.start("refund_desk", {"ticket": TICKET}, scope=SCOPE)
        line(f"Honeyguide {__version__}: one refund, two workers, one crash", "bold")
        line(f'ticket: "{TICKET}"', "dim")
        line()
        first = self.launch("worker 1", run.run_id)
        await self.follow(run.run_id, lambda: self.refunds_seen > 0)
        first.kill()  # SIGKILL: no cleanup, no goodbye
        first.wait()
        line(f"kill -9 {first.pid}: the answer never reached worker 1", "kill")
        line()
        second = self.launch("worker 2", run.run_id)
        await self.follow(run.run_id, lambda: self.finished)
        if second.wait(timeout=30) != 0:
            raise SystemExit(self.logs())
        made = await self.payments.writes(object_type="Refund")
        asked = await self.payments.writes(object_type="Refund", include_replays=True)
        calls = ", ".join(f"{self.model_calls[name]} by {name}" for name in ("worker 1", "worker 2"))
        line()
        line(f"the payments API was asked for {len(asked)} refund and made {len(made)}", "bold")
        line(f"model calls: {calls}", "bold")

    def launch(self, name: str, run_id: str) -> subprocess.Popen[bytes]:
        with (self.workdir / f"{name}.log").open("wb") as log:
            process = subprocess.Popen(  # noqa: S603 - this script again, with a fixed argument list
                [sys.executable, __file__, "--worker", str(self.workdir), name, run_id],
                stdout=log,
                stderr=subprocess.STDOUT,
            )
        say(name, f"started (pid {process.pid})")
        return process

    def logs(self) -> str:
        return "\n".join(log.read_text() for log in sorted(self.workdir.glob("*.log")))

    async def follow(self, run_id: str, done: Callable[[], bool]) -> None:
        """Tell what the journal and the payments API record, until ``done`` says stop."""
        deadline = time.monotonic() + 60
        while not done():
            # The payments API first: a refund it made was journaled as executing before it.
            refunds = await self.payments.writes(object_type="Refund")
            for event in await self.runtime.events(run_id, after_seq=self.cursor):
                self.cursor = event.seq
                self.narrate(event)
            for made in refunds[self.refunds_seen :]:
                self.refunds_seen += 1
                amount, order = made.changes["Amount"], made.changes["OrderId"]
                say("payments", f"refund made: ${amount:.2f} for order {order}")
            if time.monotonic() > deadline:
                raise SystemExit(f"the demo did not finish in time\n{self.logs()}")
            await asyncio.sleep(0.05)

    def narrate(self, event: JournalEvent) -> None:
        p, who = event.payload, self.owner
        if event.type == "run.started" and p["worker"] != who:
            if who:
                say(p["worker"], f"took over the run: {who}'s lease ran out")
            else:
                say(p["worker"], "picked up the ticket")
            self.owner = p["worker"]
        elif event.type == "superstep.started" and p["resumed"] and not self.resumed:
            self.resumed = True
            say(who, f"resumes at {p['tasks'][0].partition(':')[2]}: the triage is in the journal")
        elif event.type == "call.started":
            self.calls[event.visit, p["call"]] = p["kind"]
            if p["kind"] == "model":
                self.model_calls[who] += 1
        elif event.type == "call.completed":
            kind, out = self.calls[event.visit, p["call"]], p["output"]
            if kind == "model" and out["tool_calls"]:
                (call,) = out["tool_calls"]
                say(who, f"model: call {call['name']}({call['arguments']['order_id']})")
            elif kind == "model":
                say(who, f"model: refund ${out['parsed']['refund']:.2f} and reply")
            elif kind == "tool":
                say(who, f"tool: {out['order_id']} was {out['status']}, ${out['amount']:.2f}")
            elif kind == "step":
                say(who, "emailed the customer")
        elif event.type == "action.stage":
            stage = p["stage"]
            if stage == "executing":
                say(who, "sends the refund to the payments API")
            elif stage == "claim_expired":
                say(who, "the refund was in flight: outcome unknown")
            elif stage == "reconciled" and p["outcome"] == "applied":
                say(who, "asked the payments API by idempotency key:")
                say(who, "the refund exists, so it is not sent again")
            elif stage == "reconciled":
                say(who, "the payments API never got it: sending it now")
        elif event.type in ENDED:
            say(who, f"run {event.type.removeprefix('run.')}")
            self.finished = True


async def demo() -> None:
    with tempfile.TemporaryDirectory(prefix="honeyguide-demo-", ignore_cleanup_errors=True) as tmp:
        workdir = Path(tmp)
        runtime, payments = await open_runtime(workdir)
        try:
            await Demo(runtime, payments, workdir).show()
        finally:
            await runtime.close()


if __name__ == "__main__":
    if len(sys.argv) == 5 and sys.argv[1] == "--worker":
        asyncio.run(work(Path(sys.argv[2]), sys.argv[3], sys.argv[4]))
    else:
        asyncio.run(demo())
