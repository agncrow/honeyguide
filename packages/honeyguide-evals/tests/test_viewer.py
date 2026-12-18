"""The pages: one run, two runs side by side, and the result of a suite."""

from __future__ import annotations

import json
import re
from html.parser import HTMLParser
from typing import Any

import pytest

from honeyguide.core import EventType, JournalEvent, Principal, RunRecord, RunStatus, Trace
from honeyguide.core.canonical import content_hash
from honeyguide.evals import (
    AttemptResult,
    Baseline,
    BaselineCase,
    CaseResult,
    GatePolicy,
    Score,
    SuiteResult,
    Usage,
    compare,
    gate,
)
from honeyguide.evals.viewer import render_diff, render_report, render_trace

# -- a journal written by hand ------------------------------------------------------------------


class Journal:
    """A run's journal, written event by event."""

    def __init__(self, run_id: str = "run_1", *, step: float = 0.5) -> None:
        self.run_id = run_id
        self.step = step
        self.events: list[JournalEvent] = []
        self.numbers: dict[str, int] = {}

    def add(self, event: EventType, visit: str | None = None, /, **payload: Any) -> None:
        self.events.append(
            JournalEvent(
                run_id=self.run_id,
                seq=len(self.events) + 1,
                ts=1000.0 + self.step * len(self.events),
                type=event.value,
                visit=visit,
                payload=payload,
            )
        )

    def node(self, visit: str, *, kind: str = "function", superstep: int = 0, handoff: Any = None) -> None:
        self.add(
            EventType.NODE_STARTED,
            visit,
            node=visit.rsplit(":", 1)[-1],
            kind=kind,
            superstep=superstep,
            handoff=handoff,
        )

    def call(
        self,
        visit: str,
        kind: str,
        name: str,
        input: Any = None,
        output: Any = None,
        *,
        error: dict[str, Any] | None = None,
        meta: dict[str, Any] | None = None,
        retries: int = 0,
        stays_open: bool = False,
    ) -> int:
        number = self.numbers[visit] = self.numbers.get(visit, 0) + 1
        self.add(
            EventType.CALL_STARTED,
            visit,
            call=number,
            kind=kind,
            name=name,
            input=input,
            input_hash=content_hash(input),
            attempt=1,
        )
        for attempt in range(1, retries + 1):
            self.add(
                EventType.CALL_RETRY, visit, call=number, attempt=attempt, error={"type": "TransientError"}
            )
        if stays_open:
            return number
        if error is not None:
            self.add(EventType.CALL_FAILED, visit, call=number, error=error)
        else:
            self.add(
                EventType.CALL_COMPLETED,
                visit,
                call=number,
                output=output,
                meta={"attempts": retries + 1} if meta is None else meta,
            )
        return number

    def stage(self, visit: str, call: int, stage: str, state: str) -> None:
        self.add(EventType.ACTION_STAGE, visit, call=call, stage=stage, state=state, action="lead.set_rating")

    def done(self, visit: str, update: dict[str, Any] | None = None, **more: Any) -> None:
        self.add(EventType.NODE_COMPLETED, visit, node=visit.rsplit(":", 1)[-1], update=update or {}, **more)

    def trace(self, *, status: RunStatus = RunStatus.COMPLETED, **run: Any) -> Trace:
        record = RunRecord(
            run_id=self.run_id,
            tenant_id=run.pop("tenant_id", "acme"),
            principal=run.pop("principal", Principal(id="desk", kind="service")),
            workflow=run.pop("workflow", "route"),
            workflow_version="1",
            status=status,
            input=run.pop("input", {"lead_id": "L1"}),
            created_at=1000.0,
            **run,
        )
        return Trace(run=record, events=self.events)


def model_answer(content: str = "", *, asks: str | None = None) -> dict[str, Any]:
    calls = [{"id": f"call_{asks}", "name": asks, "arguments": {}}] if asks else []
    return {
        "content": content,
        "model": "small",
        "provider": "scripted",
        "usage": {"input_tokens": 90, "output_tokens": 10},
        "cost_usd": 0.002,
        "tool_calls": calls,
    }


def routed(
    run_id: str = "run_1",
    *,
    answer: str = "Rated the lead.",
    employees: int = 5200,
    question: str = "Rate the lead.",
    extra_tool: bool = False,
    short: bool = False,
    step: float = 0.5,
) -> Trace:
    """A lead is loaded, an agent asks a tool, proposes a write and answers."""
    journal = Journal(run_id, step=step)
    journal.add(EventType.RUN_CREATED, workflow="route")
    journal.node("0.0:load")
    journal.call("0.0:load", "lookup", "crm:Lead", {"id": "L1"}, {"fields": {"Company": "Initech"}})
    journal.done("0.0:load", {"company": "Initech"})
    journal.node("1.0:router", kind="agent", superstep=1)
    journal.call("1.0:router", "model", "route_lead", {"prompt": question}, model_answer(asks="company_size"))
    if extra_tool:
        journal.call("1.0:router", "tool", "credit_check", {"company": "Initech"}, {"ok": True})
    journal.call("1.0:router", "tool", "company_size", {"company": "Initech"}, {"employees": employees})
    if not short:
        write = journal.call(
            "1.0:router",
            "action",
            "lead.set_rating",
            {"params": {"lead_id": "L1", "rating": "hot"}},
            {"status": "succeeded", "reasons": []},
            meta={"action_id": "act_1"},
        )
        journal.stage("1.0:router", write, "proposed", "proposed")
        journal.stage("1.0:router", write, "executed", "succeeded")
        journal.call(
            "1.0:router", "model", "route_lead", {"prompt": question, "turn": 2}, model_answer(answer)
        )
    journal.done("1.0:router", {"result": answer})
    journal.add(EventType.RUN_COMPLETED, result={"result": answer})
    return journal.trace(state={"company": "Initech", "result": answer}, result={"result": answer})


# -- reading a page -----------------------------------------------------------------------------

TAGS = {
    "html", "head", "meta", "title", "style", "body", "main", "header", "footer", "section", "div", "span",
    "p", "h1", "h2", "b", "i", "pre", "ul", "ol", "li", "dl", "dt", "dd", "details", "summary", "table",
    "thead", "tbody", "tr", "th", "td", "svg", "circle", "path",
}  # fmt: skip
ATTRIBUTES = {
    "class", "style", "tabindex", "role", "aria-label", "aria-hidden", "viewbox", "d", "cx", "cy", "r", "lang",
    "charset", "name", "content", "http-equiv", "open",
}  # fmt: skip
VOID = {"meta", "circle", "path"}
STYLE = re.compile(r"(left|width):\d{1,3}\.\d\d%(;(left|width):\d{1,3}\.\d\d%)?")
CLASS = re.compile(r"[a-z0-9\- ]+")


class Page(HTMLParser):
    """A page as a browser would read it: its tags, its attributes and its text."""

    def __init__(self, source: str) -> None:
        super().__init__(convert_charrefs=True)
        self.source = source
        self.tags: list[str] = []
        self.attributes: list[tuple[str, str, str]] = []
        self.pieces: list[str] = []
        self.by_class: dict[str, list[str]] = {}
        self.by_tag: dict[str, list[str]] = {}
        self._open: list[tuple[str, list[str], list[str]]] = []
        self._in_style = False
        self.feed(source)
        self.close()

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.tags.append(tag)
        classes: list[str] = []
        for name, value in attrs:
            self.attributes.append((tag, name, value or ""))
            if name == "class":
                classes = (value or "").split()
        if tag == "style":
            self._in_style = True
        if tag not in VOID:
            self._open.append((tag, classes, []))

    def handle_endtag(self, tag: str) -> None:
        if tag in VOID:
            return
        if tag == "style":
            self._in_style = False
        while self._open:
            name, classes, parts = self._open.pop()
            text = " ".join(" ".join(parts).split())
            self.by_tag.setdefault(name, []).append(text)
            for css in classes:
                self.by_class.setdefault(css, []).append(text)
            if self._open:
                self._open[-1][2].append(text)
            if name == tag:
                break

    def handle_data(self, data: str) -> None:
        if self._in_style:
            return
        self.pieces.append(data)
        if self._open:
            self._open[-1][2].append(data)

    @property
    def text(self) -> str:
        """The text a reader sees. Elements are set apart by a blank, and white space is made one blank."""
        return " ".join(" ".join(self.pieces).split())

    def all(self, css: str) -> list[str]:
        """The text of every element of a class, in the order in which the elements end."""
        return self.by_class.get(css, [])

    def tagged(self, tag: str) -> list[str]:
        """The text of every element with a tag name, in the order in which the elements end."""
        return self.by_tag.get(tag, [])


def audit(source: str) -> Page:
    """Check that a page can do nothing but be read, and hand it back parsed."""
    page = Page(source)
    assert source.startswith("<!DOCTYPE html>")
    assert set(page.tags) <= TAGS, set(page.tags) - TAGS
    names = {name for _, name, _ in page.attributes}
    assert names <= ATTRIBUTES, names - ATTRIBUTES
    for tag, name, value in page.attributes:
        if name == "style":
            assert STYLE.fullmatch(value), value
        if name == "class":
            assert CLASS.fullmatch(value), value
        if name == "content" and tag == "meta":
            assert "http" not in value
    policy = [value for tag, name, value in page.attributes if tag == "meta" and name == "content"]
    assert "default-src 'none'; style-src 'unsafe-inline'" in policy
    lowered = source.lower()
    for forbidden in (
        "<script",
        "javascript:",
        "@import",
        "url(",
        "<link",
        "<img",
        "<iframe",
        "<form",
        "<a ",
    ):
        assert forbidden not in lowered, forbidden
    return page


# -- every page ---------------------------------------------------------------------------------


def sample_result() -> SuiteResult:
    return SuiteResult(
        suite="desk",
        target="route",
        started_at=1_800_000_000.0,
        cases=[
            CaseResult(
                case_id="refund",
                description="A customer asks for a refund.",
                attempts=[
                    AttemptResult(
                        attempt=1, passed=True, score=1.0, usage=Usage(cost_usd=0.01), latency_ms=1200
                    ),
                    AttemptResult(
                        attempt=2,
                        passed=False,
                        score=0.5,
                        scores=[
                            Score(name="output.reply", value=0.0, passed=False, reason="the reply is empty")
                        ],
                        output={"reply": ""},
                        usage=Usage(cost_usd=0.03),
                        latency_ms=1800,
                        trace_file="traces/refund.2.json",
                    ),
                ],
            )
        ],
    )


def pages() -> dict[str, str]:
    return {
        "trace": render_trace(routed()),
        "diff": render_diff(routed("run_1"), routed("run_2", employees=12)),
        "report": render_report(sample_result()),
    }


@pytest.mark.parametrize("name", ["trace", "diff", "report"])
def test_a_page_stands_alone_and_can_only_be_read(name: str) -> None:
    source = pages()[name]

    page = audit(source)

    assert "http://" not in source
    assert "https://" not in source
    assert page.text.endswith("Honeyguide")
    assert page.tags.count("title") == 1


@pytest.mark.parametrize("name", ["trace", "diff", "report"])
def test_the_same_input_gives_the_same_page(name: str) -> None:
    assert pages()[name] == pages()[name]


def test_a_page_made_from_a_saved_trace_is_the_same_page() -> None:
    trace = routed()

    assert render_trace(Trace.from_json(trace.to_json())) == render_trace(trace)


# -- text that other people wrote ---------------------------------------------------------------

HOSTILE = "<script>alert(1)</script><img src=x onerror=alert(2)>\"'><svg onload=alert(3)>&lt;"
BREAKER = '" onmouseover="alert(4)" x="'


def hostile_trace(run_id: str = "run_<b>x</b>") -> Trace:
    journal = Journal(run_id)
    journal.add(EventType.RUN_CREATED, workflow=HOSTILE)
    journal.node(f"0.0:{HOSTILE}", kind=BREAKER, handoff={HOSTILE: BREAKER})
    journal.call(
        f"0.0:{HOSTILE}",
        BREAKER,
        HOSTILE,
        {HOSTILE: BREAKER},
        {"content": HOSTILE, "model": HOSTILE, "tool_calls": [{"name": BREAKER}], "status": HOSTILE},
        meta={HOSTILE: BREAKER, "replayed": True, "source": HOSTILE},
    )
    write = journal.call(
        f"0.0:{HOSTILE}", "action", HOSTILE, {"x": 1}, {"status": HOSTILE, "reasons": [BREAKER]}
    )
    journal.add(EventType.ACTION_STAGE, f"0.0:{HOSTILE}", call=write, stage=HOSTILE, state=BREAKER)
    journal.call(f"0.0:{HOSTILE}", "tool", BREAKER, None, error={"type": HOSTILE, "message": BREAKER})
    journal.call(f"0.0:{HOSTILE}", "action", BREAKER, {"y": 2}, stays_open=True)
    journal.add(
        EventType.NODE_FAILED, f"0.0:{HOSTILE}", node=HOSTILE, error={"type": HOSTILE, "message": BREAKER}
    )
    journal.add(EventType.CUSTOM, None, name=HOSTILE, payload={BREAKER: HOSTILE})
    return journal.trace(
        status=RunStatus.FAILED,
        tenant_id=HOSTILE,
        principal=Principal(id=BREAKER),
        workflow=HOSTILE,
        input={HOSTILE: BREAKER},
        state={BREAKER: HOSTILE, "plain": 1},
        error={"type": HOSTILE, "message": BREAKER},
        waiting_on=[HOSTILE, BREAKER],
    )


def only_as_text(page: Page) -> None:
    """Hostile text is on the page for the reader, and nowhere else."""
    assert "<script>alert(1)</script>" not in page.source
    assert "<img src=x" not in page.source
    assert "<svg onload" not in page.source
    assert 'onmouseover="alert(4)"' not in page.source
    assert "<script>alert(1)</script>" in page.text
    assert 'onmouseover="alert(4)"' in page.text
    for _, name, value in page.attributes:
        if name != "aria-label":
            assert "alert" not in value, (name, value)


def test_text_from_a_run_never_becomes_markup_on_the_run_page() -> None:
    page = audit(render_trace(hostile_trace(), title=HOSTILE))

    only_as_text(page)
    assert page.all("call")  # the calls are there, with their hostile names shown as text
    labels = [value for _, name, value in page.attributes if name == "aria-label"]
    assert any("alert(1)" in label for label in labels)


def test_text_from_two_runs_never_becomes_markup_on_the_comparison_page() -> None:
    left, right = hostile_trace("run_a"), hostile_trace("run_b")
    right.run.state[BREAKER] = "changed"
    right.events[2].payload["input_hash"] = "other"
    right.events[2].payload["input"] = {HOSTILE: "changed"}

    page = audit(render_diff(left, right, left_name=HOSTILE, right_name=BREAKER, title=HOSTILE))

    only_as_text(page)
    assert "first difference: different input" in page.text


def test_text_from_a_suite_never_becomes_markup_on_the_report() -> None:
    result = SuiteResult(
        suite=HOSTILE,
        target=BREAKER,
        metadata={HOSTILE: BREAKER},
        cases=[
            CaseResult(
                case_id=HOSTILE,
                description=BREAKER,
                attempts=[
                    AttemptResult(
                        attempt=1,
                        passed=False,
                        score=0.0,
                        hard_failed=True,
                        scores=[
                            Score(name=HOSTILE, value=0.0, passed=False, hard=True, reason=BREAKER),
                            Score(name=BREAKER, value=0.0, passed=False, pending=True),
                        ],
                        status=HOSTILE,
                        error=BREAKER,
                        output={HOSTILE: BREAKER},
                        trace_file=HOSTILE,
                    )
                ],
            )
        ],
    )
    verdict = gate(result, Baseline(suite=HOSTILE, cases={HOSTILE: BaselineCase(passes=5, runs=5)}))

    page = audit(render_report(result, gate=verdict, title=HOSTILE))

    only_as_text(page)
    assert "The gate failed." in page.text


# -- one run ------------------------------------------------------------------------------------


def test_the_run_page_leads_with_the_run_and_its_totals() -> None:
    page = audit(render_trace(routed()))

    assert page.all("tile") == [
        "Calls 5",
        "Model calls 2",
        "Tool calls 1",
        "Tokens 200",
        "Cost $0.0040",
        f"Time {page.all('tile')[5].removeprefix('Time ')}",
    ]
    assert "Run run_1" in page.text
    assert "route 1 · tenant acme · service desk · mode live · 1970-01-01 00:16:40 UTC" in page.text
    assert page.all("status")[0] == "completed"


def test_calls_are_numbered_in_the_order_that_does_not_depend_on_timing() -> None:
    journal = Journal()
    journal.add(EventType.RUN_CREATED)
    # Two visits of one superstep, journaled in the order they happened to finish.
    journal.node("0.1:beta")
    journal.node("0.0:alpha")
    journal.call("0.1:beta", "tool", "second", {}, {})
    journal.call("0.0:alpha", "tool", "first", {}, {})
    journal.done("0.1:beta")
    journal.done("0.0:alpha")

    page = audit(render_trace(journal.trace()))

    assert page.all("what") == ["tool first", "tool second"]
    assert [text.split()[0] for text in page.all("visit")] == ["alpha", "beta"]
    assert [text.split()[0] for text in page.all("call")] == ["1", "2"]


def test_a_call_shows_what_a_reader_wants_before_it_is_opened() -> None:
    page = audit(render_trace(routed()))

    assert page.all("what") == [
        "lookup crm:Lead",
        "model route_lead small · 100 tokens · $0.0020 · asks for company_size",
        "tool company_size",
        "action lead.set_rating succeeded",
        "model route_lead small · 100 tokens · $0.0020",
    ]


def test_an_opened_call_shows_its_input_its_result_and_the_ledger_of_a_write() -> None:
    page = audit(render_trace(routed()))

    write = page.all("call")[3]
    assert "call 1.0:router#3" in write
    assert "action id act_1" in write
    assert "ledger proposed executed (succeeded)" in write
    assert 'input { "params": { "lead_id": "L1", "rating": "hot" } }' in write
    assert 'result { "reasons": [], "status": "succeeded" }' in write
    assert page.all("stages") == ["proposed executed (succeeded)"]
    # Notes that say nothing are left out: one try is the normal case.
    assert "tries" not in page.text
    assert "attempts" not in page.all("call")[0]


def test_failed_retried_and_open_calls_say_so() -> None:
    journal = Journal()
    journal.add(EventType.RUN_CREATED)
    journal.node("0.0:work", kind="agent")
    journal.call("0.0:work", "tool", "flaky", {}, {"ok": True}, retries=2)
    journal.call(
        "0.0:work", "tool", "broken", {}, error={"type": "PermanentError", "message": "no such plan"}
    )
    write = journal.call("0.0:work", "action", "lead.assign_owner", {"params": {}}, stays_open=True)
    journal.stage("0.0:work", write, "proposed", "proposed")
    journal.stage("0.0:work", write, "approval_requested", "awaiting_approval")
    trace = journal.trace(status=RunStatus.WAITING, waiting_on=["approval:act_9"])

    page = audit(render_trace(trace))

    flaky, broken, waiting = page.all("call")
    assert "completed" in flaky
    assert "tries 3" in flaky
    assert "failed" in broken
    assert page.all("what")[1] == "tool broken PermanentError: no such plan"
    assert 'error { "message": "no such plan", "type": "PermanentError" }' in broken
    assert page.all("what")[2] == "action lead.assign_owner awaiting approval"
    assert "open" in waiting
    assert "The call was still open when the trace was taken." in waiting
    assert "ledger proposed approval_requested (awaiting_approval)" in waiting
    assert "Waiting on approval:act_9" in page.text
    assert page.all("status")[0] == "waiting"
    assert page.all("tile")[0] == "Calls 3 1 failed"
    assert page.all("visit") == ["work 0.0:work open"]


def test_a_failed_run_shows_its_error_and_the_node_that_failed() -> None:
    journal = Journal()
    journal.add(EventType.RUN_CREATED)
    journal.node("0.0:work")
    journal.add(
        EventType.NODE_FAILED, "0.0:work", node="work", error={"type": "ValueError", "message": "bad lead"}
    )
    trace = journal.trace(status=RunStatus.FAILED, error={"type": "ValueError", "message": "bad lead"})

    page = audit(render_trace(trace))

    assert page.all("status")[0] == "failed"
    assert 'Error { "message": "bad lead", "type": "ValueError" }' in page.text
    assert page.all("visit") == ["work 0.0:work failed ValueError: bad lead"]
    assert "No calls." in page.text
    assert page.all("visitend") == [
        'what the node gave back error { "message": "bad lead", "type": "ValueError" }'
    ]


def test_a_node_visit_shows_what_it_was_given_and_what_it_gave_back() -> None:
    journal = Journal()
    journal.add(EventType.RUN_CREATED)
    journal.node("0.0:plan", handoff={"task": "research Initech"})
    journal.done(
        "0.0:plan",
        {"plan": ["a", "b"], "owner": "u1"},
        goto=["research"],
        terminal={"reason": "done early"},
        taint={"labels": [{"source": "crm:Lead/L1#Company"}]},
    )
    journal.node("1.0:quiet", superstep=1)
    journal.done("1.0:quiet")

    page = audit(render_trace(journal.trace()))

    plan, quiet = page.all("visitend")
    assert plan.startswith("state update: owner, plan ")
    assert 'handed over to the node { "task": "research Initech" }' in plan
    assert 'state update { "owner": "u1", "plan": [ "a", "b" ] }' in plan
    assert 'sends the run to [ "research" ]' in plan
    assert 'ends the run with { "reason": "done early" }' in plan
    assert 'provenance of the values { "labels": [ { "source": "crm:Lead/L1#Company" } ] }' in plan
    assert quiet == "what the node gave back The node changed nothing in the state."
    assert "The run made no calls." not in page.text


def test_a_run_without_calls_says_so() -> None:
    journal = Journal()
    journal.add(EventType.RUN_CREATED)

    page = audit(render_trace(journal.trace()))

    assert "The run made no calls." in page.text
    assert page.all("tile")[0] == "Calls 0"


def bars(page: Page) -> list[str]:
    return [value for tag, name, value in page.attributes if name == "style" and "left" in value]


def test_each_call_has_a_bar_on_the_time_axis_of_the_run() -> None:
    journal = Journal(step=1.0)
    journal.add(EventType.RUN_CREATED)  # at 0 s
    journal.node("0.0:work")  # at 1 s
    journal.call("0.0:work", "tool", "one", {}, {})  # from 2 s to 3 s
    journal.call("0.0:work", "tool", "two", {}, {})  # from 4 s to 5 s
    journal.call("0.0:work", "tool", "three", {}, stays_open=True)  # from 6 s, never ends
    journal.add(EventType.RUN_PARKED)  # at 7 s, and the span is 7 s... made 8 s by one more event
    journal.add(EventType.CUSTOM, None, name="tick")

    page = audit(render_trace(journal.trace(status=RunStatus.WAITING)))

    assert bars(page) == ["left:25.00%;width:12.50%", "left:50.00%;width:12.50%", "left:75.00%;width:25.00%"]
    assert page.all("ticks") == ["0 ms 2 s 4 s 6 s 8 s"]
    assert page.all("when") == ["1 s", "1 s", ""]
    labels = [value for _, name, value in page.attributes if name == "aria-label"]
    assert labels == [
        "work/tool:one: starts +2 s, 1 s",
        "work/tool:two: starts +4 s, 1 s",
        "work/tool:three: starts +6 s, still open",
    ]
    assert page.all("tip")[2] == "still open tool three starts +6 s · open"
    assert "Each bar runs from the start of a call to its end" in page.text
    failed_or_open = [
        value for _, name, value in page.attributes if name == "class" and value.startswith("bar ")
    ]
    assert failed_or_open == ["bar open"]


def test_a_run_on_a_test_clock_has_no_time_axis() -> None:
    page = audit(render_trace(routed(step=0.0)))

    assert bars(page) == []
    assert page.all("axis") == []
    assert page.all("track") == []
    assert (
        "Every event of this run carries the same time, as on a test clock, so no time axis is drawn."
        in page.text
    )
    assert len(page.all("call")) == 5


def test_long_values_are_cut_at_the_length_given() -> None:
    journal = Journal()
    journal.add(EventType.RUN_CREATED)
    journal.node("0.0:work")
    journal.call(
        "0.0:work", "tool", "big", {"text": "x" * 500}, {"text": "TAIL" + "y" * 500 + "END-OF-RESULT"}
    )
    journal.done("0.0:work")

    whole = audit(render_trace(journal.trace()))
    cut = audit(render_trace(journal.trace(), max_chars=120))

    assert "END-OF-RESULT" in whole.text
    assert "END-OF-RESULT" not in cut.text
    assert "TAIL" in cut.text
    whole_length = len(json.dumps({"text": "TAIL" + "y" * 500 + "END-OF-RESULT"}, indent=2))
    assert f"… (cut, {whole_length} characters in all)" in cut.text


def test_calls_answered_from_a_recording_are_marked() -> None:
    journal = Journal()
    journal.add(EventType.RUN_CREATED)
    journal.node("0.0:work")
    journal.call(
        "0.0:work", "model", "triage", {}, model_answer("hi"), meta={"replayed": True, "source": "recording"}
    )
    journal.call("0.0:work", "tool", "plan", {}, {}, meta={"replayed": True, "source": "override"})
    journal.call("0.0:work", "tool", "live", {}, {})
    journal.done("0.0:work")

    page = audit(render_trace(journal.trace(mode="replay")))

    assert page.all("what") == [
        "model replayed triage small · 100 tokens · $0.0020",
        "tool replayed plan",
        "tool live",
    ]
    recorded, overridden, live = page.all("call")
    assert "replayed answered from the recording, not run again" in recorded
    assert "replayed answered from an override given for the replay, not run again" in overridden
    assert "not run again" not in live
    assert "mode replay" in page.text


def test_the_journal_lists_every_event_and_shows_call_payloads_once() -> None:
    trace = routed()

    page = audit(render_trace(trace))

    assert f"All {len(trace.events)} journal events" in page.text
    journal = page.all("journal")[0]
    for event in trace.events:
        assert f"{event.seq} +" in journal
    assert journal.count("(shown with the call, under Calls)") >= 2 * len(trace.calls())
    # The input of the write is on the page once: with its call.
    assert page.source.count("&quot;rating&quot;: &quot;hot&quot;") == 1
    assert 'run.completed {"result":{"result":"Rated the lead."}}' in journal


def test_the_input_the_final_state_and_the_result_close_the_run_page() -> None:
    page = audit(render_trace(routed()))

    assert 'input { "lead_id": "L1" }' in page.text
    assert 'final state { "company": "Initech", "result": "Rated the lead." }' in page.text
    assert page.text.count('result { "result": "Rated the lead." }') == 1


def test_a_title_replaces_the_run_id_as_the_heading() -> None:
    page = audit(render_trace(routed(), title="The lead that went wrong"))

    assert page.all("viz-root")[0].startswith("The lead that went wrong route 1")
    assert "<title>The lead that went wrong</title>" in page.source


# -- two runs -----------------------------------------------------------------------------------


def marks(page: Page) -> list[str]:
    """The comparison column, row by row."""
    return page.all("cmp")


def test_two_equal_runs_are_said_to_be_equal() -> None:
    page = audit(render_diff(routed("run_1"), routed("run_2")))

    assert "The runs made the same calls, with the same inputs and results." in page.text
    assert marks(page) == ["same"] * 5
    assert "0 rows of 5 differ." in page.text
    assert "The final states are equal (2 fields)." in page.text
    assert page.all("first") == []
    assert "≠" not in page.text


@pytest.mark.parametrize(
    ("change", "number", "where", "how"),
    [
        ({"employees": 12}, 3, "router / company_size", "different result"),
        ({"question": "Rate it."}, 2, "router / route_lead", "different input"),
        ({"answer": "Left the lead."}, 5, "router / route_lead", "different result"),
    ],
)
def test_the_first_difference_is_named_and_marked(
    change: dict[str, Any], number: int, where: str, how: str
) -> None:
    left, right = routed("run_1"), routed("run_2", **change)

    page = audit(render_diff(left, right, left_name="recorded", right_name="replayed"))

    divergence = left.first_divergence(right)
    assert divergence is not None
    assert divergence.index == number - 1
    assert f"The runs differ from call {number} ({where}): {how}." in page.text
    assert len(page.all("first")) == 1
    assert page.all("first")[0].startswith(f"{number} ")
    assert marks(page)[number - 1] == f"first difference: {how}"
    assert marks(page)[: number - 1] == ["same"] * (number - 1)


def test_rows_after_the_first_difference_are_compared_too() -> None:
    page = audit(render_diff(routed("run_1"), routed("run_2", question="Rate it."), left_name="recorded"))

    # Both model calls got another prompt. What lies between them is the same.
    assert marks(page) == ["same", "first difference: different input", "same", "same", "different input"]
    assert "2 rows of 5 differ." in page.text


def test_a_call_that_ended_differently_is_its_own_kind_of_difference() -> None:
    def run(run_id: str, *, fails: bool) -> Trace:
        journal = Journal(run_id)
        journal.add(EventType.RUN_CREATED)
        journal.node("0.0:work")
        if fails:
            journal.call(
                "0.0:work", "tool", "plan", {"id": 1}, error={"type": "PermanentError", "message": "gone"}
            )
        else:
            journal.call("0.0:work", "tool", "plan", {"id": 1}, {"plan": "pro"})
        return journal.trace()

    page = audit(render_diff(run("a", fails=False), run("b", fails=True)))

    assert "The runs differ from call 1 (work / plan): ended differently." in page.text
    assert marks(page) == ["first difference: ended differently"]
    row = page.all("pairrow")[0]
    assert 'left: result { ≠ "plan": "pro" }' in row
    assert 'right: result { ≠ "message": "gone", ≠ "type": "PermanentError" }' in row


def test_one_extra_call_does_not_make_everything_after_it_look_different() -> None:
    left, right = routed("run_1"), routed("run_2", extra_tool=True)

    page = audit(render_diff(left, right, left_name="recorded", right_name="replayed"))

    divergence = left.first_divergence(right)
    assert divergence is not None
    assert (divergence.index, divergence.reason) == (2, "call")
    assert "The runs differ from call 3 (router / credit_check): only in replayed." in page.text
    assert marks(page) == ["same", "same", "first difference: only in replayed", "same", "same", "same"]
    assert "1 row of 6 differ." in page.text
    extra = page.all("pairrow")[2]
    assert extra.startswith("3 no call tool router / credit_check completed")
    assert "recorded: input No such call." in extra
    assert 'replayed: result { "ok": true }' in extra


def test_a_run_that_stopped_early_misses_the_calls_at_the_end() -> None:
    page = audit(render_diff(routed("run_1"), routed("run_2", short=True)))

    assert "The runs differ from call 4 (router / lead.set_rating): only in left." in page.text
    assert marks(page) == ["same", "same", "same", "first difference: only in left", "only in left"]
    assert "2 rows of 5 differ." in page.text


def test_another_call_in_the_same_place_is_a_different_call() -> None:
    def run(run_id: str, tool: str) -> Trace:
        journal = Journal(run_id)
        journal.add(EventType.RUN_CREATED)
        journal.node("0.0:work")
        journal.call("0.0:work", "tool", tool, {}, {})
        return journal.trace()

    page = audit(render_diff(run("a", "plan"), run("b", "price")))

    assert "The runs differ from call 1 (work / plan): different call." in page.text
    assert marks(page) == ["first difference: different call"]


def test_an_opened_row_marks_the_lines_that_differ() -> None:
    page = audit(render_diff(routed("run_1"), routed("run_2", employees=12)))

    row = page.all("pairrow")[2]
    assert 'left: input { "company": "Initech" }' in row
    assert 'left: result { ≠ "employees": 5200 }' in row
    assert 'right: result { ≠ "employees": 12 }' in row
    assert page.all("chg") == ['≠ "employees": 5200', '≠ "employees": 12']


def test_the_final_states_are_compared_field_by_field() -> None:
    left = routed("run_1")
    right = routed("run_2", answer="Left the lead.")
    right.run.state["owner"] = "u1"
    del left.run.state["company"]

    page = audit(render_diff(left, right, left_name="recorded", right_name="replayed"))

    state = page.all("state")[0]
    assert state.startswith("field recorded replayed ")
    assert 'company (not set) "Initech"' in state
    assert 'owner (not set) "u1"' in state
    assert 'result "Rated the lead." "Left the lead."' in state
    assert "0 other fields are equal." in page.text


def test_fields_that_are_equal_are_counted_and_not_listed() -> None:
    left, right = routed("run_1"), routed("run_2", answer="Left the lead.")

    page = audit(render_diff(left, right))

    assert "company" not in page.all("state")[0]
    assert "1 other field is equal." in page.text


def test_the_comparison_names_both_runs() -> None:
    left, right = routed("run_1"), routed("run_2")

    page = audit(
        render_diff(left, right, left_name="recorded", right_name="replayed", title="Replay of run_1")
    )

    assert "<title>Replay of run_1</title>" in page.source
    assert "recorded: route 1 · tenant acme" in page.text
    assert "replayed: route 1 · tenant acme" in page.text
    assert page.all("tile") == [
        "recorded completed run_1 5 calls · 200 tokens · $0.0040",
        "replayed completed run_2 5 calls · 200 tokens · $0.0040",
    ]
    assert page.all("pairhead") == ["# recorded replayed comparison"]


def test_two_runs_without_calls_can_be_compared() -> None:
    def empty(run_id: str) -> Trace:
        journal = Journal(run_id)
        journal.add(EventType.RUN_CREATED)
        return journal.trace(state={"a": 1})

    page = audit(render_diff(empty("a"), empty("b")))

    assert "Neither run made a call." in page.text
    assert "The final states are equal (1 field)." in page.text


# -- the result of a suite ----------------------------------------------------------------------


def case(
    case_id: str,
    passes: int,
    runs: int,
    *,
    check: str = "output.reply",
    reason: str = "the reply is empty",
    hard: bool = False,
    errors: int = 0,
    waiting: int = 0,
    cost: float = 0.01,
    ms: float = 1500.0,
    description: str = "",
) -> CaseResult:
    """A case of which the first ``passes`` attempts passed and the rest failed ``check``."""
    attempts = []
    for number in range(1, runs + 1):
        passed = number <= passes
        could_not_run = not passed and number > runs - errors
        scores = [] if passed else [Score(name=check, value=0.0, passed=False, hard=hard, reason=reason)]
        attempts.append(
            AttemptResult(
                attempt=number,
                passed=passed,
                score=1.0 if passed else 0.25,
                hard_failed=hard and not passed,
                scores=[] if could_not_run else scores,
                status="error" if could_not_run else "completed",
                error="the model could not be reached" if could_not_run else None,
                output=None if could_not_run else {"reply": "Refunded." if passed else ""},
                usage=Usage(cost_usd=cost),
                latency_ms=ms,
            )
        )
    for number in range(runs + 1, runs + waiting + 1):
        attempts.append(
            AttemptResult(
                attempt=number,
                passed=None,
                score=0.0,
                scores=[Score(name="judge:tone", value=0.0, passed=False, pending=True, review_id="rev_1")],
                usage=Usage(cost_usd=cost),
                latency_ms=ms,
            )
        )
    return CaseResult(case_id=case_id, description=description, attempts=attempts)


def suite_result(*cases: CaseResult, **settings: Any) -> SuiteResult:
    return SuiteResult(
        suite="desk", target="route", started_at=1_800_000_000.0, cases=list(cases), **settings
    )


def accepted(**cases: tuple[int, int]) -> Baseline:
    return Baseline(
        suite="desk",
        cases={name: BaselineCase(passes=passes, runs=runs) for name, (passes, runs) in cases.items()},
    )


def test_the_report_leads_with_the_pass_rate_and_its_interval() -> None:
    result = suite_result(case("refund", 14, 20), case("address", 20, 20), pass_mark=0.8)

    page = audit(render_report(result))

    assert (result.passes, result.runs) == (34, 40)
    low, high = result.interval
    assert (round(low, 2), round(high, 2)) == (0.71, 0.93)
    assert page.all("tile") == [
        "Pass rate 85% 34 of 40 attempts · 95% interval 71% to 93%",
        "Failed a hard check 0 attempts",
        "Could not be run 0 attempts",
        "Wait for a review 0 attempts",
        "Cost $0.40",
        "Mean time 1.50 s per attempt",
    ]
    assert page.all("hero") == [page.all("tile")[0]]
    assert "Eval report: desk" in page.text
    assert "target route · 2 cases · 40 attempts · pass mark 0.8 · 2027-01-15 08:00:00 UTC" in page.text
    assert "<title>Eval report: desk</title>" in page.source


def test_one_case_and_one_attempt_are_not_called_cases_and_attempts() -> None:
    page = audit(render_report(suite_result(case("refund", 1, 1))))

    assert "target route · 1 case · 1 attempt · 2027-01-15 08:00:00 UTC" in page.text
    assert page.all("tile")[0] == "Pass rate 100% 1 of 1 attempt · 95% interval 21% to 100%"


def test_a_result_without_a_verdict_does_not_claim_a_pass_rate() -> None:
    page = audit(render_report(SuiteResult(suite="desk")))

    assert page.all("tile")[0] == "Pass rate none yet no attempt has a verdict"
    assert page.all("hero") == []
    assert "0 cases · 0 attempts" in page.text
    assert "0%" not in page.text


def rows(page: Page, css: str) -> list[str]:
    """The body rows of the table with a class."""
    table = page.all(css)[0]
    return [
        row
        for row in page.tagged("tr")
        if row in table and not row.startswith(("case ", "check ", "attempt "))
    ]


def test_every_case_has_a_row_with_its_rate_its_interval_and_its_failed_checks() -> None:
    result = suite_result(
        case("refund", 14, 20, description="A customer asks for a refund."),
        case("address", 20, 20, cost=0.0, ms=50.0),
    )

    page = audit(render_report(result))

    table = page.all("cases")[0]
    assert table.startswith("case pass rate passed rate 95% interval failed checks mean cost mean time ")
    refund = (
        "refund A customer asks for a refund. 14 of 20 passed (70%) 95% interval 48% to 85% "
        "14 of 20 70% 48% to 85% output.reply (6) $0.01 1.50 s"
    )
    address = "address 20 of 20 passed (100%) 95% interval 84% to 100% 20 of 20 100% 84% to 100% $0 50 ms"
    assert table.endswith(f"{refund} {address}")
    assert "The bar is the share of attempts that passed." in page.text
    assert "baseline" not in page.text
    assert "Gate" not in page.text


def meters(page: Page) -> list[tuple[str, list[str]]]:
    """Every meter of the case table: its classes, then the styles of its fill, tick and interval."""
    found: list[tuple[str, list[str]]] = []
    inside = False
    for _, name, value in page.attributes:
        if name == "class":
            if value.startswith("meter"):
                found.append((value, []))
                inside = True
            elif value == "tip":
                inside = False
        elif name == "style" and inside:
            found[-1][1].append(value)
    return found


def test_the_bar_of_a_case_is_its_pass_rate_with_the_interval_under_it() -> None:
    page = audit(render_report(suite_result(case("refund", 14, 20), case("address", 20, 20))))

    assert meters(page) == [
        ("meter", ["width:70.00%", "left:48.10%;width:37.35%"]),
        ("meter", ["width:100.00%", "left:83.89%;width:16.11%"]),
    ]
    labels = [value for _, name, value in page.attributes if name == "aria-label"]
    assert labels[:2] == [
        "14 of 20 passed (70%). 95% interval 48% to 85%",
        "20 of 20 passed (100%). 95% interval 84% to 100%",
    ]
    assert page.all("tip")[0] == "14 of 20 passed (70%) 95% interval 48% to 85%"
    focusable = [value for tag, name, value in page.attributes if name == "tabindex"]
    assert focusable == ["0"] * 3  # two meters and the bar of the one failed check


def test_a_gate_says_whether_the_result_may_go_on_and_why_not() -> None:
    result = suite_result(case("refund", 6, 20), case("address", 20, 20))
    verdict = gate(result, accepted(refund=(19, 20), address=(20, 20)), GatePolicy(min_pass_rate=0.9))

    page = audit(render_report(result, gate=verdict))

    assert not verdict.passed
    assert "Gate The gate failed." in page.text
    assert page.all("reasons") == [" ".join(verdict.reasons)]
    assert "the suite passes 65% of its attempts, below the minimum of 90%" in page.text
    assert "refund: regressed from 19/20 to 6/20" in page.text
    assert "Against the baseline 1 case regressed, 0 improved, 1 unchanged." in page.text
    assert (
        "All attempts pooled, the pass rate fell by more than chance explains (p < 0.001, level 0.05)."
        in page.text
    )


def test_a_gate_that_passes_says_so() -> None:
    result = suite_result(case("refund", 20, 20))

    page = audit(render_report(result, gate=gate(result, accepted(refund=(19, 20)))))

    assert "Gate The gate passed." in page.text
    assert page.all("reasons") == []
    assert "0 cases regressed, 0 improved, 1 unchanged." in page.text
    assert "the pass rate did not fall significantly (p = 1.000, level 0.05)" in page.text


def test_every_case_is_set_against_the_baseline() -> None:
    result = suite_result(case("refund", 6, 20), case("address", 20, 20), case("invoice", 3, 3))
    baseline = accepted(refund=(19, 20), address=(12, 20), cancel=(5, 5))

    page = audit(render_report(result, gate=gate(result, baseline)))

    table = page.all("cases")[0]
    assert table.startswith(
        "case pass rate passed rate 95% interval baseline against the baseline failed checks mean cost mean time "
    )
    assert "6 of 20 30% 15% to 52% 19 of 20 regressed -65 points, p < 0.001 output.reply (14)" in table
    assert "20 of 20 100% 84% to 100% 12 of 20 improved +40 points, p = 0.003" in table
    assert "invoice 3 of 3 passed (100%) 95% interval 44% to 100% 3 of 3 100% 44% to 100% new case" in table
    assert table.endswith("cancel 5 of 5 not run")
    assert "The dashed tick is the pass rate in the baseline." in page.text
    assert meters(page) == [
        ("meter bad", ["width:30.00%", "left:95.00%", "left:14.55%;width:37.35%"]),
        ("meter", ["width:100.00%", "left:60.00%", "left:83.89%;width:16.11%"]),
        ("meter", ["width:100.00%", "left:43.85%;width:56.15%"]),
    ]
    assert page.all("tip")[0] == "6 of 20 passed (30%) 95% interval 15% to 52% baseline 19 of 20 (95%)"
    assert "1 case regressed, 1 improved, 0 unchanged." in page.text


def test_a_comparison_can_be_shown_without_a_gate() -> None:
    result = suite_result(case("refund", 6, 20))

    page = audit(render_report(result, comparison=compare(result, accepted(refund=(19, 20)))))

    assert "Gate" not in page.text
    assert "Against the baseline 1 case regressed, 0 improved, 0 unchanged." in page.text
    assert "19 of 20 regressed" in page.all("cases")[0]


def test_a_state_is_never_shown_by_color_alone() -> None:
    result = suite_result(case("refund", 6, 20, hard=True), case("address", 18, 20, errors=2, waiting=1))

    page = audit(render_report(result, gate=gate(result, accepted(refund=(19, 20), address=(20, 20)))))

    table = page.all("cases")[0]
    assert "regressed -65 points, p < 0.001 output.reply (14) 14 failed a hard check" in table
    assert "2 could not be run 1 wait for a review" in table
    # Every icon stands next to a word that says the same.
    assert all(text for text in page.all("status"))
    assert page.tags.count("svg") == len(page.all("status"))
    assert page.all("tile")[1:4] == [
        "Failed a hard check 14 attempts",
        "Could not be run 2 attempts",
        "Wait for a review 1 attempts",
    ]


def test_the_checks_that_failed_are_ranked_by_the_number_of_attempts() -> None:
    result = suite_result(
        case("refund", 14, 20),
        case(
            "address", 8, 20, check="no_write:lead.assign_owner", reason="the lead was reassigned", hard=True
        ),
        case("invoice", 18, 20),
    )

    page = audit(render_report(result))

    assert "Checks that failed, by number of attempts" in page.text
    assert rows(page, "rank") == [
        "no_write:lead.assign_owner hard 12 attempts no_write:lead.assign_owner of 60 attempts in all 12",
        "output.reply 8 attempts output.reply of 60 attempts in all 8",
    ]
    widths = [
        value
        for tag, name, value in page.attributes
        if name == "style" and value.startswith("width") and tag == "span"
    ]
    assert widths[-2:] == ["width:100.00%", "width:66.67%"]
    labels = [value for _, name, value in page.attributes if name == "aria-label"]
    assert labels[-2:] == [
        "no_write:lead.assign_owner: failed in 12 of 60 attempts",
        "output.reply: failed in 8 of 60 attempts",
    ]


def test_a_result_without_a_failed_check_has_no_ranking() -> None:
    page = audit(render_report(suite_result(case("refund", 5, 5))))

    assert "Checks that failed" not in page.text
    assert page.all("rank") == []


def test_every_attempt_is_listed_with_the_reason_each_check_gave() -> None:
    refund = case("refund", 1, 3, errors=1, waiting=1)
    refund.attempts[1].trace_file = "traces/refund.2.json"
    result = suite_result(
        refund, case("address", 1, 2, check="no_leak", reason="GLOBEX appears in the reply", hard=True)
    )

    page = audit(render_report(result))

    assert "refund: 1 of 3 passed, 1 wait for a review" in page.text
    assert "address: 1 of 2 passed" in page.text
    assert rows(page, "attempts")[:4] == [
        "1 passed 1.00 completed $0.01 1.50 s",
        '2 failed 0.25 completed output.reply: the reply is empty output { "reply": "" } '
        "trace: traces/refund.2.json $0.01 1.50 s",
        "3 could not be run 0.25 error the model could not be reached $0.01 1.50 s",
        "4 waits for a review 0.00 completed judge:tone: waits for a review $0.01 1.50 s",
    ]
    hard = page.all("attempts")[1]
    assert (
        'failed a hard check 0.25 completed no_leak hard : GLOBEX appears in the reply output { "reply": "" }'
        in hard
    )
    # The answer of an attempt that passed is not repeated on the page.
    assert "Refunded." not in page.text


def test_the_attempts_of_a_small_failing_suite_are_open() -> None:
    def opened(result: SuiteResult) -> int:
        page = audit(render_report(result))
        return sum(1 for tag, name, _ in page.attributes if tag == "details" and name == "open")

    assert opened(suite_result(case("refund", 1, 2), case("address", 2, 2))) == 1
    assert opened(suite_result(case("refund", 2, 2))) == 0
    many = [case(f"case-{number}", 1, 2) for number in range(4)]
    assert opened(suite_result(*many)) == 0


def test_the_cost_of_the_judges_is_named_next_to_the_cost_of_the_runs() -> None:
    judged = case("refund", 2, 2)
    judged.attempts[0].scores.append(
        Score(name="judge:tone", value=1.0, passed=True, details={"judge_cost_usd": 0.004})
    )
    judged.attempts[1].scores.append(
        Score(name="judge:tone", value=1.0, passed=True, details={"judge_cost_usd": 0.004})
    )

    page = audit(render_report(suite_result(judged)))

    assert page.all("tile")[4] == "Cost $0.02 and $0.0080 for judges"


def test_what_was_kept_with_the_result_is_shown_and_the_title_can_be_set() -> None:
    result = suite_result(case("refund", 2, 2), metadata={"commit": "abc123", "model": "small"})

    page = audit(render_report(result, title="Nightly evals"))

    assert "<title>Nightly evals</title>" in page.source
    assert page.tagged("h1") == ["Nightly evals"]
    assert 'Notes kept with the result { "commit": "abc123", "model": "small" }' in page.text
    assert "Notes kept with the result" not in render_report(suite_result(case("refund", 2, 2)))


def test_a_long_answer_is_cut_at_the_length_given() -> None:
    long = case("refund", 0, 1)
    long.attempts[0].output = {"reply": "START" + "z" * 400 + "END-OF-ANSWER"}

    assert "END-OF-ANSWER" in render_report(suite_result(long))
    cut = audit(render_report(suite_result(long), max_chars=80))
    assert "START" in cut.text
    assert "END-OF-ANSWER" not in cut.text
    assert "characters in all)" in cut.text


def test_a_result_read_from_a_file_gives_the_same_report(tmp_path: Any) -> None:
    result = suite_result(case("refund", 6, 20), case("address", 20, 20), metadata={"commit": "abc"})
    verdict = gate(result, accepted(refund=(19, 20), address=(20, 20)))

    again = SuiteResult.load(result.save(tmp_path / "result.json"))

    assert render_report(
        again, gate=gate(again, accepted(refund=(19, 20), address=(20, 20)))
    ) == render_report(result, gate=verdict)
