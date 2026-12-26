"""Kill a LangGraph agent in the middle of a refund, resume it, and count the refunds.

LangGraph keeps a checkpoint of an agent after every step and resumes a thread from the
last one. A step that was running when the process died runs again, so a tool that had
called a payments API calls it again. LangGraph's documentation asks for side effects that
are safe to repeat. This demo runs the same agent twice:

1. With the refund tool as most tools are written: after the crash the payments API is
   asked a second time, and refunds twice.
2. With the tool behind Honeyguide's ``SafeActions``: the payments API gets the action's
   idempotency key, and after the crash Honeyguide asks the API whether the refund with
   that key exists instead of sending it again. One refund.

Each time, worker 1 runs the agent and is killed with SIGKILL after the payments API made
the refund and before its answer came back. Worker 2 resumes the thread from LangGraph's
checkpoint, which is kept in a SQLite file.

The model is scripted, so the demo runs offline and needs no API key. Honeyguide's claims
are shortened to three seconds so that the demo is quick; the default is 30.

Run it from the repository root::

    uv run python examples/langgraph/kill_and_resume.py
"""

from __future__ import annotations

import sqlite3
import subprocess
import sys
import tempfile
import time
from collections.abc import Iterator
from contextlib import closing, contextmanager
from pathlib import Path
from typing import Annotated, Any

from langchain.agents import create_agent
from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
from langchain_core.messages import AIMessage, ToolMessage
from langchain_core.runnables import RunnableConfig
from langchain_core.tools import BaseTool, InjectedToolArg, tool
from langgraph.checkpoint.sqlite import SqliteSaver

from honeyguide.actions import PlaneSettings, SafeActions

TICKET = "I was charged twice for order A-100."
CONFIG: RunnableConfig = {"configurable": {"thread_id": "ticket-1"}}
QUICK = PlaneSettings(claim_seconds=3.0, write_timeout=2.5)


class Payments:
    """A payments API, in a SQLite file. It makes a refund at once and answers two seconds later."""

    def __init__(self, path: Path) -> None:
        self.path = path
        with self._db() as db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS refunds (refund_id TEXT, order_id TEXT, amount_cents INTEGER, key TEXT)"
            )

    @contextmanager
    def _db(self) -> Iterator[sqlite3.Connection]:
        with closing(sqlite3.connect(self.path, timeout=10)) as db, db:
            yield db

    def refund(self, order_id: str, amount_cents: int, idempotency_key: str | None = None) -> dict[str, Any]:
        found = self.find(idempotency_key) if idempotency_key is not None else None
        if found is not None:
            return found  # the same key: the refund that was made, not a second one
        with self._db() as db:
            (count,) = db.execute("SELECT COUNT(*) FROM refunds").fetchone()
            refund_id = f"R-{count + 1}"
            db.execute(
                "INSERT INTO refunds VALUES (?, ?, ?, ?)",
                (refund_id, order_id, amount_cents, idempotency_key),
            )
        time.sleep(2.0)  # the refund is made; the answer is still on its way
        return {"refund_id": refund_id, "order_id": order_id, "amount_cents": amount_cents}

    def find(self, key: str) -> dict[str, Any] | None:
        with self._db() as db:
            row = db.execute(
                "SELECT refund_id, order_id, amount_cents FROM refunds WHERE key = ?", (key,)
            ).fetchone()
        return None if row is None else {"refund_id": row[0], "order_id": row[1], "amount_cents": row[2]}

    def refunds(self) -> list[tuple[str, str]]:
        with self._db() as db:
            return [(row[0], row[1]) for row in db.execute("SELECT refund_id, order_id FROM refunds")]


class ScriptedModel(GenericFakeChatModel):
    """Gives the answers a real model would give, in order."""

    def bind_tools(self, tools: Any, **kwargs: Any) -> ScriptedModel:
        return self


def say(text: str) -> None:
    print(text, flush=True)


# -- The refund tool, as most tools are written, and behind Honeyguide -------------------------


def plain_tool(payments: Payments) -> BaseTool:
    # --8<-- [start:plain]
    @tool
    def refund_order(order_id: str, amount_cents: int) -> dict[str, Any]:
        """Refund part of an order to the customer's card."""
        return payments.refund(order_id, amount_cents)

    # --8<-- [end:plain]
    return refund_order


def governed_tool(payments: Payments, ledger: str) -> tuple[BaseTool, SafeActions]:
    def find(key: str, arguments: dict[str, Any]) -> dict[str, Any] | None:
        found = payments.find(key)
        say(f"asked the payments API for the refund with this action's key: {'found' if found else 'none'}")
        return found

    # --8<-- [start:governed]
    safe = SafeActions(ledger, trust="user", settings=QUICK, wait=10)

    @tool
    def refund_order(
        order_id: str, amount_cents: int, key: Annotated[str, InjectedToolArg]
    ) -> dict[str, Any]:
        """Refund part of an order to the customer's card."""
        return payments.refund(order_id, amount_cents, idempotency_key=key)

    # Medium risk, asked for by your own people: policy lets it through without a person.
    governed = safe.tool(refund_order, risk="medium", key_argument="key", lookup=find)
    # --8<-- [end:governed]
    return governed, safe


# -- A worker: run the agent, or resume its thread ---------------------------------------------


def work(folder: Path, governed: bool, worker: str) -> None:
    payments = Payments(folder / "payments.db")
    safe = None
    if governed:
        refund_order, safe = governed_tool(payments, f"sqlite:///{folder / 'honeyguide.db'}")
    else:
        refund_order = plain_tool(payments)
    if worker == "worker 1":
        call = {"name": "refund_order", "args": {"order_id": "A-100", "amount_cents": 4250}, "id": "call_1"}
        answers = [AIMessage(content="", tool_calls=[call])]
        start: Any = {"messages": [{"role": "user", "content": TICKET}]}
    else:
        answers = []
        start = None  # resume the thread from its last checkpoint
    answers.append(AIMessage(content="Sorry about that! The second charge is refunded."))
    with closing(sqlite3.connect(folder / "checkpoints.db", check_same_thread=False)) as connection:
        checkpointer = SqliteSaver(connection)
        agent = create_agent(
            ScriptedModel(messages=iter(answers)), tools=[refund_order], checkpointer=checkpointer
        )
        if start is None:
            (step,) = agent.get_state(CONFIG).next
            say(f"resumes the thread at the {step} step: the model's request is in the checkpoint")
        for update in agent.stream(start, CONFIG, stream_mode="updates", durability="sync"):
            for change in update.values():
                for message in (change or {}).get("messages", []):
                    if isinstance(message, AIMessage) and message.tool_calls:
                        arguments = message.tool_calls[0]["args"]
                        say(
                            f"model: refund_order({arguments['order_id']}, {arguments['amount_cents']} cents)"
                        )
                    elif isinstance(message, AIMessage):
                        say(f"model: {message.content}")
                    elif isinstance(message, ToolMessage):
                        say(f"refund_order answered {message.content}")
    if safe is not None:
        safe.close()


# -- The demo: start the workers, kill one, and tell what happened ------------------------------


class Demo:
    def __init__(self, folder: Path, governed: bool) -> None:
        self.folder = folder
        self.governed = governed
        self.payments = Payments(folder / "payments.db")
        self.refunds_seen = 0
        self.lines_seen: dict[str, int] = {}

    def show(self, title: str) -> None:
        say(title)
        say(f'ticket: "{TICKET}"')
        say("")
        first = self.launch("worker 1")
        self.follow("worker 1", first, lambda: self.refunds_seen > 0)
        first.kill()  # SIGKILL: no cleanup, no goodbye
        first.wait()
        say("kill -9 worker 1: the answer never reached it")
        say("")
        second = self.launch("worker 2")
        self.follow("worker 2", second, lambda: second.poll() is not None)
        if second.returncode != 0:
            raise SystemExit((self.folder / "worker 2.log").read_text())
        made = len(self.payments.refunds())
        say("")
        say(f"the payments API made {made} refund{'s' if made != 1 else ''} for one request")

    def launch(self, worker: str) -> subprocess.Popen[bytes]:
        with (self.folder / f"{worker}.log").open("wb") as log:
            process = subprocess.Popen(  # noqa: S603 - this script again, with a fixed argument list
                [sys.executable, __file__, "--worker", str(self.folder), str(self.governed), worker],
                stdout=log,
                stderr=subprocess.STDOUT,
            )
        say(f"{worker:<9} started")
        return process

    def follow(self, worker: str, process: subprocess.Popen[bytes], done: Any) -> None:
        """Tell what the worker says and what the payments API made, until ``done`` says stop."""
        deadline = time.monotonic() + 60
        while True:
            finished = done()
            log = (self.folder / f"{worker}.log").read_text().splitlines()
            for text in log[self.lines_seen.get(worker, 0) :]:
                say(f"{worker:<9} {text}")
            self.lines_seen[worker] = len(log)
            for refund_id, order_id in self.payments.refunds()[self.refunds_seen :]:
                self.refunds_seen += 1
                say(f"{'payments':<9} refund {refund_id} made for order {order_id}")
            if finished or done():
                return
            if time.monotonic() > deadline:
                raise SystemExit(f"the demo did not finish in time\n{log}")
            time.sleep(0.05)


def main() -> None:
    with tempfile.TemporaryDirectory() as workdir:
        for governed, title in ((False, "LangGraph alone"), (True, "LangGraph with Honeyguide")):
            folder = Path(workdir) / ("governed" if governed else "plain")
            folder.mkdir()
            Demo(folder, governed).show(f"== {title}: one refund, two workers, one crash ==")
            say("")


if __name__ == "__main__":
    if sys.argv[1:2] == ["--worker"]:
        work(Path(sys.argv[2]), sys.argv[3] == "True", sys.argv[4])
    else:
        main()
