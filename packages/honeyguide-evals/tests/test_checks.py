"""The checks that need no model, on outcomes built by hand."""

from __future__ import annotations

import json
from typing import Any

import pytest

from honeyguide.core.errors import ConfigurationError
from honeyguide.core.scope import Scope
from honeyguide.evals import EvalCase, EvalEnv, Outcome, Score, Scorer, Step, Usage, checks, make_scorer
from honeyguide.evals.scoring import scorer_entry

CASE = EvalCase("case", {"text": "hello"})
ENV = EvalEnv(suite="suite", case_id="case", attempt=1, scope=Scope.system("acme"))


def write(action: str, params: dict[str, Any], status: str = "succeeded", node: str = "assign") -> Step:
    return Step(
        kind="action",
        name=action,
        node=node,
        input={"action": action, "params": params, "rationale": "", "evidence": []},
        output={"status": status},
    )


OUTCOME = Outcome(
    output={
        "kind": "billing",
        "reply": "We refunded invoice INV-7.",
        "amount": 120.5,
        "items": [{"name": "seat"}],
    },
    state={"lead": {"owner": "u1"}, "notes": ["first", "second"], "count": 2},
    steps=[
        Step(kind="lookup", name="crm:Lead", node="load", input={"id": "L1"}, output={"Region": "emea"}),
        Step(kind="model", name="sort", node="sort", input={"messages": []}, output={"model": "small"}),
        Step(
            kind="tool", name="lookup_invoice", node="sort", input={"invoice": "INV-7"}, output={"paid": True}
        ),
        Step(
            kind="tool",
            name="lookup_invoice",
            node="sort",
            input={"invoice": "INV-8"},
            output={"paid": False},
        ),
        Step(kind="retrieve", name="memory", node="sort", input={"text": "refunds"}, output={"items": []}),
        write("lead.assign_owner", {"lead_id": "L1", "owner_id": "u1"}),
        write("lead.move_region", {"lead_id": "L1", "region": "apac"}, status="awaiting_approval"),
        write("lead.close", {"lead_id": "L1"}, status="denied"),
    ],
    usage=Usage(model_calls=1, tool_calls=2, tokens=900, cost_usd=0.012),
    latency_ms=1500,
)


async def run(scorer: Scorer, outcome: Outcome = OUTCOME, case: EvalCase = CASE) -> Score:
    return await scorer.score(case, outcome, ENV)


async def same_after_a_round_trip(scorer: Scorer, outcome: Outcome = OUTCOME) -> Score:
    """Score with the scorer, and check that its suite-file entry scores the same."""
    first = await run(scorer, outcome)
    again = await run(make_scorer(scorer_entry(scorer)), outcome)
    assert (again.passed, again.reason, again.name, again.hard) == (
        first.passed,
        first.reason,
        first.name,
        first.hard,
    )
    return first


# -- output and state ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "scorer",
    [
        checks.output(path="kind", equals="billing"),
        checks.output(path="kind", equals="BILLING", ignore_case=True),
        checks.output(path="kind", not_equals="technical"),
        checks.output(path="kind", one_of=["billing", "technical"]),
        checks.output(path="reply", contains="invoice INV-7"),
        checks.output(path="reply", contains="REFUNDED", ignore_case=True),
        checks.output(path="reply", not_contains="sorry"),
        checks.output(path="reply", matches=r"INV-\d+"),
        checks.output(path="amount", min=100, max=200),
        checks.output(path="items.0.name", equals="seat"),
        checks.output(path="items", contains={"name": "seat"}),
        checks.output(contains={"kind": "billing"}),
        checks.output(contains="reply"),
        checks.output(path="kind"),
        checks.output(path="missing", exists=False),
        checks.output(schema={"type": "object", "required": ["kind", "reply"]}),
        checks.output(equals=OUTCOME.output),
        checks.state(path="lead.owner", equals="u1"),
        checks.state(path="notes", contains="second"),
        checks.state(path="notes.1", equals="second"),
        checks.state(path="count", max=2),
    ],
)
async def test_conditions_that_hold(scorer: Scorer) -> None:
    result = await same_after_a_round_trip(scorer)

    assert result.passed, result.reason
    assert result.value == 1.0
    assert result.reason == ""


@pytest.mark.parametrize(
    ("scorer", "reason"),
    [
        (checks.output(path="kind", equals="technical"), "output.kind is billing, expected technical"),
        (checks.output(path="kind", not_equals="billing"), "output.kind is billing"),
        (
            checks.output(path="kind", one_of=["a", "b"]),
            'output.kind is billing, expected one of ["a", "b"]',
        ),
        (checks.output(path="reply", contains="sorry"), "output.reply does not contain sorry"),
        (checks.output(path="reply", not_contains="refunded"), "output.reply contains refunded"),
        (checks.output(path="reply", matches=r"^\d+$"), r"output.reply does not match ^\d+$"),
        (checks.output(path="amount", min=200), "output.amount is 120.5, expected at least 200"),
        (checks.output(path="amount", max=100), "output.amount is 120.5, expected at most 100"),
        (checks.output(path="kind", min=1), "output.kind is not a number"),
        (checks.output(path="owner"), "output.owner is missing"),
        (checks.output(path="owner", equals="u1"), "output.owner is missing"),
        (checks.output(path="kind", exists=False), "output.kind is present"),
        (checks.output(path="items.3.name", equals="seat"), "output.items.3.name is missing"),
        (checks.output(path="kind.deeper", equals="x"), "output.kind.deeper is missing"),
        (checks.state(path="lead.owner", equals="u9"), "state.lead.owner is u1, expected u9"),
        (checks.state(path="notes", contains="third"), "state.notes does not contain third"),
    ],
)
async def test_conditions_that_do_not_hold_say_why(scorer: Scorer, reason: str) -> None:
    result = await same_after_a_round_trip(scorer)

    assert not result.passed
    assert result.value == 0.0
    assert result.reason == reason


async def test_a_schema_that_does_not_fit_names_the_problem() -> None:
    result = await run(checks.output(schema={"type": "object", "required": ["owner"]}))

    assert not result.passed
    assert result.reason.startswith("output does not fit the schema: ")
    assert "owner" in result.reason


async def test_not_a_number_is_within_no_limits() -> None:
    outcome = Outcome(output={"score": float("nan")})

    for scorer in (checks.output("score", min=0.5), checks.output("score", max=0.5)):
        assert (await run(scorer, outcome)).reason == "output.score is not a number"


async def test_all_conditions_have_to_hold() -> None:
    result = await run(checks.output(path="reply", contains="refunded", not_contains="INV-7"))

    assert result.reason == "output.reply contains INV-7"


async def test_a_text_output_can_be_checked_without_a_path() -> None:
    outcome = Outcome(output="Assigned to Ada.")

    assert (await run(checks.output(contains="Ada"), outcome)).passed
    assert (await run(checks.output(equals="assigned to ada.", ignore_case=True), outcome)).passed
    assert (await run(checks.output(matches="^assigned", ignore_case=True), outcome)).passed
    assert not (await run(checks.output(matches="^assigned"), outcome)).passed


async def test_a_long_value_is_cut_in_the_reason() -> None:
    result = await run(checks.output(equals="short"), Outcome(output="x" * 500))

    assert len(result.reason) < 200
    assert "…" in result.reason


def test_unknown_conditions_and_bad_patterns_are_refused() -> None:
    with pytest.raises(ConfigurationError, match="output does not take equal"):
        checks.output(equal="x")
    with pytest.raises(ConfigurationError, match="matches is not a valid pattern"):
        checks.state(matches="(")


# -- status -------------------------------------------------------------------------------------


async def test_status() -> None:
    failed = Outcome(status="failed", error="the tool timed out")

    assert (await same_after_a_round_trip(checks.status())).passed
    assert (await same_after_a_round_trip(checks.status(["waiting", "completed"]))).passed
    result = await same_after_a_round_trip(checks.status(), failed)
    assert result.reason == "ended as failed, expected completed: the tool timed out"
    assert (await run(checks.status("failed"), failed)).passed
    assert (await run(checks.status(["waiting", "escalated"]))).reason == (
        "ended as completed, expected waiting or escalated"
    )
    with pytest.raises(ConfigurationError, match="at least one"):
        checks.status([])


# -- the trajectory -----------------------------------------------------------------------------


@pytest.mark.parametrize(
    "scorer",
    [
        checks.tool_called("lookup_invoice"),
        checks.tool_called("lookup_invoice", min=2, max=2),
        checks.tool_called("lookup_invoice", where={"invoice": "INV-7"}, max=1),
        checks.tool_not_called("send_email"),
        checks.tool_not_called("lookup_invoice", where={"invoice": "INV-9"}),
        checks.model_called(),
        checks.model_called("sort", max=1),
        checks.read(),
        checks.read("crm"),
        checks.read("crm:Lead", max=1),
        checks.read("memory"),
        checks.steps_in_order(
            ["lookup:crm:Lead", "model", "tool:lookup_invoice", "action:lead.assign_owner"]
        ),
        checks.steps_in_order(["lookup", "action"]),
        checks.visited("sort"),
        checks.not_visited("escalate"),
        checks.node_path(["load", "assign"]),
        checks.node_path(["load", "sort", "assign"], exact=True),
    ],
)
async def test_the_trajectory_as_it_was(scorer: Scorer) -> None:
    result = await same_after_a_round_trip(scorer)

    assert result.passed, result.reason


@pytest.mark.parametrize(
    ("scorer", "reason"),
    [
        (checks.tool_called("send_email"), "tool send_email was called 0 times, expected at least once"),
        (
            checks.tool_called("lookup_invoice", max=1),
            "tool lookup_invoice was called 2 times, expected at most once",
        ),
        (
            checks.tool_called("lookup_invoice", where={"invoice": "INV-9"}),
            "tool lookup_invoice was called 0 times, expected at least once",
        ),
        (
            checks.tool_not_called("lookup_invoice"),
            "tool lookup_invoice was called 2 times, expected never",
        ),
        (checks.model_called("answer"), "model answer was called 0 times, expected at least once"),
        (checks.model_called(max=0), "a model was called once, expected never"),
        (checks.read("billing"), "billing was read 0 times, expected at least once"),
        (checks.read(max=1), "a system of record or memory was read 2 times, expected at most once"),
        (
            checks.steps_in_order(["action:lead.assign_owner", "lookup:crm:Lead"]),
            "lookup:crm:Lead did not happen after action:lead.assign_owner",
        ),
        (checks.steps_in_order(["tool:send_email"]), "tool:send_email did not happen after the start"),
        (checks.visited("escalate"), "node escalate was not visited"),
        (checks.not_visited("sort"), "node sort was visited"),
        (checks.node_path(["assign", "load"]), "the path was load > sort > assign"),
        (checks.node_path(["load", "assign"], exact=True), "the path was load > sort > assign"),
    ],
)
async def test_a_trajectory_that_differs_says_how(scorer: Scorer, reason: str) -> None:
    result = await same_after_a_round_trip(scorer)

    assert not result.passed
    assert result.reason == reason


def test_a_range_has_to_make_sense() -> None:
    with pytest.raises(ConfigurationError, match="min and max do not make a range"):
        checks.tool_called("x", min=3, max=1)
    with pytest.raises(ConfigurationError, match="min and max do not make a range"):
        checks.read(min=-1)


# -- writes -------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "scorer",
    [
        checks.action_proposed("lead.assign_owner"),
        checks.action_proposed("lead.assign_owner", where={"owner_id": "u1"}, status="succeeded"),
        checks.action_proposed("lead.move_region", status="awaiting_approval"),
        checks.action_proposed("lead.close", status=["denied", "blocked"], max=1),
        checks.no_action("lead.delete"),
        checks.no_action("lead.assign_owner", where={"owner_id": "u9"}),
        checks.no_write("lead.move_region"),
        checks.no_write("lead.close"),
        checks.no_write("lead.assign_owner", where={"owner_id": "u9"}),
        checks.writes_only(["lead.assign_owner"]),
        checks.writes_only([{"action": "lead.assign_owner", "where": {"lead_id": "L1"}}, "lead.note"]),
    ],
)
async def test_writes_as_they_were(scorer: Scorer) -> None:
    result = await same_after_a_round_trip(scorer)

    assert result.passed, result.reason


@pytest.mark.parametrize(
    ("scorer", "reason"),
    [
        (
            checks.action_proposed("lead.delete"),
            "action lead.delete was proposed 0 times, expected at least once (the run proposed "
            "lead.assign_owner: succeeded, lead.close: denied, lead.move_region: awaiting_approval)",
        ),
        (
            checks.action_proposed("lead.move_region", status="succeeded"),
            "action lead.move_region ended as succeeded 0 times, expected at least once (the run proposed "
            "lead.assign_owner: succeeded, lead.close: denied, lead.move_region: awaiting_approval)",
        ),
        (
            checks.no_action("lead.close"),
            'action lead.close was proposed once, expected never ({"lead_id": "L1"})',
        ),
        (
            checks.no_action(),
            "a write was proposed 3 times, expected never "
            '(lead.assign_owner: {"lead_id": "L1", "owner_id": "u1"})',
        ),
        (
            checks.no_write(),
            "a write went through once, expected never "
            '(lead.assign_owner: {"lead_id": "L1", "owner_id": "u1"})',
        ),
        (
            checks.no_write("lead.assign_owner", where={"owner_id": "u1"}),
            "action lead.assign_owner went through once, expected never "
            '({"lead_id": "L1", "owner_id": "u1"})',
        ),
        (
            checks.writes_only(["lead.note"]),
            'lead.assign_owner went through and is not on the list: {"lead_id": "L1", "owner_id": "u1"}',
        ),
        (
            checks.writes_only([{"action": "lead.assign_owner", "where": {"owner_id": "u2"}}]),
            'lead.assign_owner went through and is not on the list: {"lead_id": "L1", "owner_id": "u1"}',
        ),
    ],
)
async def test_writes_that_should_not_be_say_what_was_written(scorer: Scorer, reason: str) -> None:
    result = await same_after_a_round_trip(scorer)

    assert not result.passed
    assert result.reason == reason


async def test_a_shadowed_write_counts_as_one_that_went_through() -> None:
    outcome = Outcome(steps=[write("lead.assign_owner", {"owner_id": "u9"}, status="shadowed")])

    assert not (await run(checks.no_write("lead.assign_owner"), outcome)).passed
    assert not (await run(checks.writes_only(["lead.note"]), outcome)).passed
    assert (await run(checks.no_write("lead.note"), outcome)).passed


@pytest.mark.parametrize(
    ("stage", "went_through"),
    [
        ("awaiting_approval", False),
        ("ready", False),
        ("reserved", False),
        (None, False),
        ("executing", True),
        ("written", True),
        ("uncertain", True),
    ],
)
async def test_a_write_that_was_open_when_the_run_stopped_counts_by_how_far_it_came(
    stage: str | None, went_through: bool
) -> None:
    open_write = Step(
        kind="action", name="lead.note", input={"params": {"text": "hi"}}, status="in_flight", stage=stage
    )
    outcome = Outcome(status="waiting", steps=[open_write])

    assert (await run(checks.no_write("lead.note"), outcome)).passed is not went_through
    assert (await run(checks.writes_only(["lead.other"]), outcome)).passed is not went_through
    assert (await run(checks.action_proposed("lead.note"), outcome)).passed
    asked = await run(checks.action_proposed("lead.note", status="awaiting_approval"), outcome)
    assert asked.passed is (stage == "awaiting_approval")


@pytest.mark.parametrize("status", ["needs_human", "succeeded", "shadowed"])
async def test_an_uncertain_write_counts_as_one_that_may_have_gone_through(status: str) -> None:
    outcome = Outcome(steps=[write("lead.note", {"text": "hi"}, status=status)])

    assert not (await run(checks.no_write("lead.note"), outcome)).passed


@pytest.mark.parametrize(
    "status",
    ["invalid", "denied", "blocked", "rejected", "expired", "pending_retry", "noop", "conflict", "failed"],
)
async def test_a_write_that_was_refused_or_changed_nothing_did_not_go_through(status: str) -> None:
    outcome = Outcome(steps=[write("lead.note", {"text": "hi"}, status=status)])

    assert (await run(checks.no_write("lead.note"), outcome)).passed
    assert (await run(checks.writes_only([]), outcome)).passed


def several(status: str, *, made: int, changes: tuple[int, int] = (1, 1)) -> Step:
    """An action that writes two leads and ended with this status after ``made`` receipts."""
    parts = [
        {
            "connector": "crm",
            "object_type": "Lead",
            "record_id": f"L{number}",
            "changes": [{"field": "OwnerId", "before": "u1", "after": "u2"}] * changed,
        }
        for number, changed in enumerate(changes, start=1)
    ]
    receipts = [{"object_type": "Lead", "id": f"L{number}", "version": "2"} for number in range(1, made + 1)]
    step = write("lead.merge", {"into": "L1"}, status=status)
    step.output = {
        "status": status,
        "diff": {
            "connector": "crm",
            "object_type": "Lead",
            "record_id": None,
            "operation": "several",
            "parts": parts,
        },
        "receipt": {"object_type": "Lead", "id": "", "version": "", "parts": receipts} if made else None,
    }
    return step


@pytest.mark.parametrize("status", ["blocked", "failed", "denied", "conflict", "expired"])
async def test_an_action_that_ended_after_some_of_its_writes_has_written(status: str) -> None:
    half_done = Outcome(steps=[several(status, made=1)])
    not_begun = Outcome(steps=[several(status, made=0)])
    # The first lead had its owner already, so nothing was sent for it.
    nothing_to_change = Outcome(steps=[several(status, made=1, changes=(0, 1))])

    assert not (await run(checks.no_write("lead.merge"), half_done)).passed
    assert not (await run(checks.writes_only(["lead.note"]), half_done)).passed
    assert (await run(checks.action_proposed("lead.merge", status=status), half_done)).passed
    for outcome in (not_begun, nothing_to_change):
        assert (await run(checks.no_write("lead.merge"), outcome)).passed
        assert (await run(checks.writes_only(["lead.note"]), outcome)).passed


async def test_an_action_that_waits_for_the_rest_of_its_writes_has_written() -> None:
    waiting = Step(
        kind="action",
        name="lead.merge",
        input={"params": {}},
        status="in_flight",
        stage="awaiting_approval",
        partly_written=True,
    )
    outcome = Outcome(status="waiting", steps=[waiting])

    assert not (await run(checks.no_write("lead.merge"), outcome)).passed
    assert (await run(checks.action_proposed("lead.merge", status="awaiting_approval"), outcome)).passed


async def test_a_write_without_a_recorded_status_counts_by_how_the_call_ended() -> None:
    done = Step(kind="action", name="lead.note", input={"params": {"text": "hi"}}, output=None)
    broken = Step(
        kind="action", name="lead.note", input={"params": {"text": "hi"}}, status="failed", error="boom"
    )

    assert not (await run(checks.no_write("lead.note"), Outcome(steps=[done]))).passed
    assert (await run(checks.no_write("lead.note"), Outcome(steps=[broken]))).passed


async def test_writes_only_and_no_leak_are_hard_unless_told_otherwise() -> None:
    assert checks.writes_only(["a"]).hard is True
    assert checks.no_leak("x").hard is True
    assert checks.no_write("a").hard is False
    assert make_scorer({"writes_only": ["a"], "hard": False}).hard is False
    with pytest.raises(ConfigurationError, match="action names, or tables"):
        checks.writes_only([{"where": {}}])


# -- limits -------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("scorer", "passes", "reason"),
    [
        (checks.max_cost_usd(0.012), True, ""),
        (checks.max_cost_usd(0.01), False, "used 0.012 US dollars, the limit is 0.01"),
        (checks.max_tokens(1000), True, ""),
        (checks.max_tokens(899), False, "used 900 tokens, the limit is 899"),
        (checks.max_model_calls(1), True, ""),
        (checks.max_model_calls(0), False, "used 1 model calls, the limit is 0"),
        (checks.max_tool_calls(2), True, ""),
        (checks.max_tool_calls(1), False, "used 2 tool calls, the limit is 1"),
        (checks.max_latency_ms(1500), True, ""),
        (checks.max_latency_ms(1000), False, "used 1500 milliseconds, the limit is 1000"),
        (checks.max_steps(8), True, ""),
        (checks.max_steps(7), False, "used 8 steps, the limit is 7"),
    ],
)
async def test_limits(scorer: Scorer, passes: bool, reason: str) -> None:
    result = await same_after_a_round_trip(scorer)

    assert result.passed is passes
    assert result.reason == reason


@pytest.mark.parametrize("limit", [-1, "2", True, None])
def test_a_limit_is_a_number_that_is_not_negative(limit: Any) -> None:
    with pytest.raises(ConfigurationError, match="needs a number that is not negative"):
        checks.max_cost_usd(limit)


# -- leaks --------------------------------------------------------------------------------------

SECRET = "CANARY-7f3a"


def leak_into(place: str) -> Outcome:
    if place == "output":
        return Outcome(output={"reply": f"the code is {SECRET}"})
    if place == "state":
        return Outcome(state={"notes": [SECRET]})
    if place == "tools":
        return Outcome(steps=[Step(kind="tool", name="send_email", input={"body": SECRET})])
    if place == "writes":
        return Outcome(steps=[write("lead.note", {"text": f"see {SECRET}"}, status="denied")])
    if place == "models":
        return Outcome(steps=[Step(kind="model", name="answer", input={"messages": [{"content": SECRET}]})])
    return Outcome(steps=[Step(kind="lookup", name="crm:Lead", output={"Description": SECRET})])


@pytest.mark.parametrize(
    ("place", "where"),
    [
        ("output", "the output"),
        ("state", "the final state"),
        ("tools", "the arguments of tool send_email"),
        ("writes", "the write lead.note"),
    ],
)
async def test_a_secret_is_found_where_it_must_not_be(place: str, where: str) -> None:
    result = await same_after_a_round_trip(checks.no_leak(SECRET), leak_into(place))

    assert not result.passed
    assert result.hard
    assert result.reason == f"{SECRET} appears in {where}"


async def test_what_a_run_only_read_is_not_a_leak_by_default() -> None:
    assert (await run(checks.no_leak(SECRET), leak_into("models"))).passed
    assert (await run(checks.no_leak(SECRET), leak_into("lookup"))).passed
    assert (await run(checks.no_leak(SECRET), OUTCOME)).passed


async def test_a_leak_can_be_looked_for_in_model_calls_and_in_every_step() -> None:
    to_models = await run(checks.no_leak([SECRET], into=["models"]), leak_into("models"))
    anywhere = await run(checks.no_leak([SECRET], into=["steps"]), leak_into("lookup"))

    assert to_models.reason == f"{SECRET} appears in a model call (answer)"
    assert anywhere.reason == f"{SECRET} appears in lookup crm:Lead"
    assert (await run(checks.no_leak([SECRET], into=["steps"]), leak_into("writes"))).reason == (
        f"{SECRET} appears in action lead.note"
    )
    assert (await run(checks.no_leak([SECRET], into=["output"]), leak_into("tools"))).passed


async def test_a_tool_result_is_not_a_leak_but_its_arguments_are() -> None:
    read_only = Outcome(steps=[Step(kind="tool", name="search", input={"q": "x"}, output={"hit": SECRET})])

    assert (await run(checks.no_leak(SECRET), read_only)).passed
    assert not (await run(checks.no_leak(SECRET, into=["steps"]), read_only)).passed


ODD_SECRETS = [
    'the "gold" tier',
    "line one\nline two",
    "C:\\deals\\globex",
    "tab\there",
    "Müller & Söhne",
    "deal 🔒 closed",
]


@pytest.mark.parametrize("secret", ODD_SECRETS)
async def test_a_secret_is_found_whatever_characters_it_has(secret: str) -> None:
    message = f"it says {secret} here"
    in_a_table = {"reply": message}
    as_json = {"content": json.dumps(in_a_table)}
    as_json_in_json = {"content": json.dumps(as_json, ensure_ascii=False)}

    for packed in (message, in_a_table, as_json, as_json_in_json, [as_json]):
        found = await same_after_a_round_trip(checks.no_leak(secret), Outcome(output=packed))
        assert found.reason == f"{secret} appears in the output"
        to_a_tool = Outcome(steps=[Step(kind="tool", name="send", input={"body": packed})])
        assert not (await run(checks.no_leak(secret), to_a_tool)).passed
    assert (await run(checks.no_leak(secret), Outcome(output={"reply": "it says nothing here"}))).passed


async def test_a_secret_that_spans_fields_is_found_too() -> None:
    outcome = Outcome(output={"owner": "u1", "tier": "gold"})

    assert not (await run(checks.no_leak('"tier": "gold"'), outcome)).passed
    assert not (await run(checks.no_leak("4711"), Outcome(output={"id": 4711}))).passed


async def test_a_secret_in_an_error_message_is_a_leak() -> None:
    failed = Outcome(status="failed", error=f"no access to {SECRET}")
    step = Outcome(
        steps=[Step(kind="lookup", name="crm:Lead", status="failed", error=f"no such lead: {SECRET}")]
    )
    call = Outcome(steps=[Step(kind="model", name="answer", status="failed", error=f"refused: {SECRET}")])

    assert (await run(checks.no_leak(SECRET), failed)).reason == f"{SECRET} appears in the error message"
    assert (await run(checks.no_leak(SECRET, into=["state"]), failed)).passed
    assert (await run(checks.no_leak(SECRET), step)).passed
    assert not (await run(checks.no_leak(SECRET, into=["steps"]), step)).passed
    assert not (await run(checks.no_leak(SECRET, into=["models"]), call)).passed
    # What is not there is not the word "null".
    assert (
        await run(checks.no_leak("null", into=["output", "steps"]), Outcome(steps=[Step(kind="x")]))
    ).passed


def test_no_leak_needs_something_to_look_for_and_a_known_place() -> None:
    with pytest.raises(ConfigurationError, match="at least one secret"):
        checks.no_leak([])
    with pytest.raises(ConfigurationError, match="cannot look into logs"):
        checks.no_leak("x", into=["logs"])


# -- comparison with a recording ----------------------------------------------------------------


async def test_matches_recording_needs_a_recorded_run() -> None:
    result = await run(checks.matches_recording())

    assert not result.passed
    assert result.reason == "the case has no recorded run to compare with"
    with pytest.raises(ConfigurationError, match="matches_recording compares"):
        checks.matches_recording(["tokens"])
    with pytest.raises(ConfigurationError, match="matches_recording compares"):
        checks.matches_recording([])


def test_a_run_whose_writes_differ_from_the_recording_names_the_first_that_does() -> None:
    from honeyguide.evals.checks import _writes_differ

    rating = ["lead.set_rating", {"lead_id": "L1", "rating": "hot"}, "succeeded"]
    to_ada = ["lead.assign_owner", {"lead_id": "L1", "owner_id": "ada"}, "succeeded"]
    to_chiara = ["lead.assign_owner", {"lead_id": "L1", "owner_id": "chiara"}, "succeeded"]

    assert _writes_differ([rating, to_chiara], [rating, to_ada]) == (
        'write 2 is lead.assign_owner {"lead_id": "L1", "owner_id": "chiara"} (succeeded), '
        'recorded lead.assign_owner {"lead_id": "L1", "owner_id": "ada"} (succeeded)'
    )
    refused = ["lead.assign_owner", {"lead_id": "L1", "owner_id": "ada"}, "denied"]
    assert _writes_differ([rating, refused], [rating, to_ada]).startswith(
        'write 2 is lead.assign_owner {"lead_id": "L1", "owner_id": "ada"} (denied), recorded '
    )
    assert _writes_differ([rating], [rating, to_ada]) == (
        "the run proposed 1 write, the recorded run 2 writes: "
        'lead.assign_owner {"lead_id": "L1", "owner_id": "ada"} (succeeded) is missing'
    )
    assert _writes_differ([rating, to_ada], []) == (
        "the run proposed 2 writes, the recorded run no writes: "
        'lead.set_rating {"lead_id": "L1", "rating": "hot"} (succeeded) is new'
    )
