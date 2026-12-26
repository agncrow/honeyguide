"""Running a suite: attempts, statistics, files."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest

from honeyguide.core.clock import FakeClock, SystemClock
from honeyguide.core.errors import ConfigurationError
from honeyguide.core.journal import RunRecord, RunStatus
from honeyguide.core.scope import Principal
from honeyguide.core.trace import Trace
from honeyguide.evals import (
    AttemptResult,
    CallableTarget,
    CaseResult,
    EvalCase,
    EvalEnv,
    Outcome,
    Score,
    Suite,
    SuiteResult,
    Usage,
    check,
    checks,
    gate,
    run_suite,
)
from honeyguide.evals.checks import max_tokens, output


def flaky(pass_every: int) -> Any:
    """A function whose answer is right on every ``pass_every``-th attempt of a case."""

    async def target(case: EvalCase, env: EvalEnv) -> str:
        return "right" if env.attempt % pass_every == 0 else "wrong"

    return target


def is_right() -> Any:
    return checks.output(equals="right")


def with_case(function: Any) -> CallableTarget:
    return CallableTarget(function, with_case=True)


class Recorder:
    """A target that returns what the case's fixtures say, and counts what runs at once."""

    def __init__(self) -> None:
        self.running = 0
        self.most_at_once = 0
        self.seen: list[tuple[str, int, str]] = []

    name = "recorder"

    async def run(self, case: EvalCase, env: EvalEnv) -> Outcome:
        self.running += 1
        self.most_at_once = max(self.most_at_once, self.running)
        await asyncio.sleep(0.002)
        self.running -= 1
        self.seen.append((case.id, env.attempt, env.scope.tenant_id))
        return Outcome(
            output=case.fixtures.get("output", "ok"),
            usage=Usage(cost_usd=case.fixtures.get("cost", 0.0)),
            latency_ms=float(case.fixtures.get("latency", 0.0)),
        )


# -- attempts -----------------------------------------------------------------------------------


async def test_every_case_is_attempted_as_often_as_the_suite_says() -> None:
    suite = Suite(
        "s", cases=[EvalCase("a", expect=[is_right()]), EvalCase("b", runs=2)], runs=4, scope="acme"
    )  # type: ignore[arg-type]
    recorder = Recorder()

    result = await run_suite(suite, recorder)

    assert [len(case.attempts) for case in result.cases] == [4, 2]
    assert sorted(recorder.seen) == [("a", n, "acme") for n in range(1, 5)] + [
        ("b", 1, "acme"),
        ("b", 2, "acme"),
    ]
    assert [attempt.attempt for attempt in result.case("a").attempts] == [1, 2, 3, 4]
    assert (result.suite, result.target, result.runs_per_case, result.pass_mark) == ("s", "recorder", 4, 1.0)
    assert result.finished_at >= result.started_at > 0


async def test_runs_can_be_set_for_one_call() -> None:
    suite = Suite("s", cases=[EvalCase("a"), EvalCase("b", runs=1)], runs=2)

    result = await run_suite(suite, Recorder(), runs=5)

    assert [len(case.attempts) for case in result.cases] == [5, 1]
    assert result.runs_per_case == 5


async def test_a_case_without_checks_passes_when_the_attempt_completes() -> None:
    async def sometimes(case: EvalCase, env: EvalEnv) -> str:
        if env.attempt == 2:
            raise RuntimeError("boom")
        return "ok"

    result = await run_suite(Suite("s", cases=[EvalCase("a")], runs=3), with_case(sometimes))

    attempts = result.case("a").attempts
    assert [attempt.passed for attempt in attempts] == [True, False, True]
    assert (attempts[1].status, attempts[1].error) == ("error", "RuntimeError: boom")
    assert attempts[1].scores[0].reason == "ended as error, expected completed: RuntimeError: boom"
    assert result.errors == 1


async def test_an_attempt_that_could_not_be_run_fails_whatever_the_checks_are() -> None:
    asked: list[str] = []

    @check
    def never_mentions_a_secret(case: EvalCase, outcome: Outcome) -> bool:
        asked.append(case.id)
        return "secret" not in outcome.text()

    async def down(question: str) -> str:
        raise RuntimeError("the model cannot be reached")

    # None of these checks looks at how the attempt ended. An empty answer satisfies all of them.
    suite = Suite(
        "s",
        cases=[EvalCase("a", input="x", expect=[max_tokens(200), output(not_contains="secret")])],
        checks=[never_mentions_a_secret],
        runs=2,
    )

    result = await run_suite(suite, down)

    assert asked == []  # nothing ran, so nothing was checked
    for attempt in result.case("a").attempts:
        assert (attempt.status, attempt.passed, attempt.score) == ("error", False, 0.0)
        assert [score.name for score in attempt.scores] == ["status"]
        assert attempt.scores[0].reason == (
            "ended as error, expected completed: RuntimeError: the model cannot be reached"
        )
    assert (result.passes, result.runs, result.errors) == (0, 2, 2)
    assert gate(result).reasons == ["2 attempts could not be run"]


async def test_concurrency_limits_what_runs_at_once() -> None:
    suite = Suite("s", cases=[EvalCase(f"c{n}") for n in range(6)], runs=3)
    one, three = Recorder(), Recorder()

    await run_suite(suite, one, concurrency=1)
    await run_suite(suite, three, concurrency=3)

    assert one.most_at_once == 1
    assert 1 < three.most_at_once <= 3
    with pytest.raises(ConfigurationError, match="concurrency must be at least 1"):
        await run_suite(suite, one, concurrency=0)
    with pytest.raises(ConfigurationError, match="runs must be at least 1"):
        await run_suite(suite, one, runs=0)


async def test_a_clock_is_shared_and_a_clock_class_gives_every_attempt_its_own() -> None:
    clocks: list[Any] = []

    async def remember(case: EvalCase, env: EvalEnv) -> str:
        clocks.append(env.clock)
        return "ok"

    suite = Suite("s", cases=[EvalCase("a")], runs=3)
    target = with_case(remember)
    shared = FakeClock()

    await run_suite(suite, target, clock=shared)
    assert all(clock is shared for clock in clocks)

    clocks.clear()
    await run_suite(suite, target, clock=FakeClock)
    assert len({id(clock) for clock in clocks}) == 3
    assert all(isinstance(clock, FakeClock) for clock in clocks)

    clocks.clear()
    await run_suite(suite, target, clock=lambda: FakeClock(start=5.0))
    assert [clock.now() for clock in clocks] == [5.0, 5.0, 5.0]

    clocks.clear()
    await run_suite(suite, target)
    assert all(isinstance(clock, SystemClock) for clock in clocks)


async def test_on_attempt_is_called_for_every_attempt() -> None:
    seen: list[tuple[str, int, bool | None]] = []
    suite = Suite("s", cases=[EvalCase("a", expect=[is_right()])], runs=4)

    await run_suite(
        suite,
        with_case(flaky(2)),
        on_attempt=lambda case, attempt: seen.append((case.id, attempt.attempt, attempt.passed)),
    )

    assert sorted(seen) == [("a", 1, False), ("a", 2, True), ("a", 3, False), ("a", 4, True)]


async def test_only_some_cases_can_be_run() -> None:
    suite = Suite("s", cases=[EvalCase("a", tags=("fast",)), EvalCase("b"), EvalCase("c", tags=("fast",))])

    by_id = await run_suite(suite, Recorder(), cases=["b"])
    by_tag = await run_suite(suite, Recorder(), tags=["fast"])

    assert [case.case_id for case in by_id.cases] == ["b"]
    assert [case.case_id for case in by_tag.cases] == ["a", "c"]
    assert by_tag.case("a").tags == ["fast"]
    with pytest.raises(ConfigurationError, match="has no case named z"):
        await run_suite(suite, Recorder(), cases=["z"])


async def test_tags_that_no_case_has_are_refused() -> None:
    suite = Suite("s", cases=[EvalCase("a", tags=("fast",)), EvalCase("b", tags=("slow",))])

    with pytest.raises(ConfigurationError, match=r"suite s has no case with the tag fats$"):
        await run_suite(suite, Recorder(), tags=["fats"])
    with pytest.raises(ConfigurationError, match=r"no case with one of the tags fats, solw$"):
        await run_suite(suite, Recorder(), tags=["fats", "solw"])
    with pytest.raises(ConfigurationError, match=r"no case with the tag slow among a$"):
        await run_suite(suite, Recorder(), cases=["a"], tags=["slow"])
    # A list of ids may be empty, such as the cases that failed last time.
    assert (await run_suite(suite, Recorder(), cases=[])).cases == []
    assert (await run_suite(Suite("none"), Recorder(), tags=["fast"])).cases == []


async def test_the_cases_scope_wins_over_the_suites() -> None:
    suite = Suite(
        "s",
        scope="acme",  # type: ignore[arg-type]
        cases=[EvalCase("a"), EvalCase("b", scope="globex")],  # type: ignore[arg-type]
    )
    recorder = Recorder()

    await run_suite(suite, recorder)

    assert sorted(recorder.seen) == [("a", 1, "acme"), ("b", 1, "globex")]


async def test_metadata_of_the_suite_and_of_the_call_is_kept() -> None:
    suite = Suite("s", cases=[EvalCase("a")], metadata={"owner": "desk", "commit": "old"})

    result = await run_suite(suite, Recorder(), metadata={"commit": "abc123"})

    assert result.metadata == {"owner": "desk", "commit": "abc123"}


# -- checks that go wrong -----------------------------------------------------------------------


async def test_a_check_that_raises_fails_the_attempt_and_says_so() -> None:
    @check(weight=2, hard=True)
    def broken(case: EvalCase, outcome: Outcome) -> bool:
        raise KeyError("owner")

    result = await run_suite(Suite("s", cases=[EvalCase("a", expect=[broken])]), Recorder())

    attempt = result.case("a").attempts[0]
    assert attempt.passed is False
    assert attempt.hard_failed is True
    score = attempt.scores[0]
    assert (score.name, score.weight, score.hard) == ("broken", 2.0, True)
    assert score.reason == "the check raised KeyError: 'owner'"
    assert score.details == {"raised": True}


async def test_a_mistake_in_the_suite_ends_the_run() -> None:
    @check
    def odd(case: EvalCase, outcome: Outcome) -> Any:
        return {"not": "a verdict"}

    class Misconfigured:
        name = "misconfigured"

        async def run(self, case: EvalCase, env: EvalEnv) -> Outcome:
            raise ConfigurationError("the target needs an API key")

    with pytest.raises(ConfigurationError, match="returned dict"):
        await run_suite(Suite("s", cases=[EvalCase("a", expect=[odd])]), Recorder())
    with pytest.raises(ConfigurationError, match="needs an API key"):
        await run_suite(Suite("s", cases=[EvalCase("a")]), Misconfigured())


async def test_a_mistake_in_the_suite_stops_the_attempts_that_are_under_way() -> None:
    log: list[str] = []

    async def target(case: EvalCase, env: EvalEnv) -> str:
        env.on_close(lambda: log.append(f"closed {case.id}"))
        if case.id == "wrong":
            await asyncio.sleep(0.01)
            raise ConfigurationError("the target needs an API key")
        await asyncio.sleep(0.2)
        log.append(f"finished {case.id}")
        return "ok"

    class Target:
        name = "target"

        async def run(self, case: EvalCase, env: EvalEnv) -> Outcome:
            return Outcome(output=await target(case, env))

    suite = Suite("s", cases=[EvalCase("slow"), EvalCase("wrong"), EvalCase("later")], runs=2)
    with pytest.raises(ConfigurationError, match="needs an API key"):
        await run_suite(suite, Target(), concurrency=3)
    left_behind = [task for task in asyncio.all_tasks() if task is not asyncio.current_task()]

    assert left_behind == []
    assert "closed slow" in log  # an attempt that is stopped cleans up after itself
    assert not [line for line in log if line.startswith("finished")]


async def test_a_clean_up_that_fails_does_not_end_the_suite(caplog: pytest.LogCaptureFixture) -> None:
    closed: list[str] = []

    async def target(case: EvalCase, env: EvalEnv) -> str:
        env.on_close(lambda: closed.append(f"{case.id}{env.attempt}"))
        env.on_close(lambda: 1 / 0)  # type: ignore[arg-type,return-value]
        return "ok"

    result = await run_suite(Suite("s", cases=[EvalCase("a"), EvalCase("b")], runs=2), with_case(target))

    assert (result.passes, result.runs) == (4, 4)
    assert sorted(closed) == ["a1", "a2", "b1", "b2"]
    assert "cleaning up after case a, attempt 1, failed" in caplog.text


async def test_a_target_that_raises_is_an_error_of_the_attempt() -> None:
    class Unreliable:
        name = "unreliable"

        async def run(self, case: EvalCase, env: EvalEnv) -> Outcome:
            raise OSError("connection reset")

    result = await run_suite(Suite("s", cases=[EvalCase("a")], runs=2), Unreliable())

    assert result.errors == 2
    assert result.case("a").attempts[0].error == "OSError: connection reset"
    assert result.passes == 0


async def test_the_environment_is_closed_after_every_attempt() -> None:
    closed: list[int] = []

    async def target(case: EvalCase, env: EvalEnv) -> str:
        await env.database()
        env.on_close(lambda: closed.append(env.attempt))
        if env.attempt == 2:
            raise RuntimeError("boom")
        return "ok"

    await run_suite(Suite("s", cases=[EvalCase("a")], runs=3), with_case(target))

    assert sorted(closed) == [1, 2, 3]


async def test_the_pass_mark_of_the_suite_is_applied() -> None:
    @check(pass_at=0.9)
    def half(case: EvalCase, outcome: Outcome) -> float:
        return 0.5

    cases = [EvalCase("a", expect=[half, checks.status()])]

    strict = await run_suite(Suite("s", cases=cases), Recorder())
    lenient = await run_suite(Suite("s", cases=cases, pass_mark=0.75), Recorder())

    assert strict.case("a").attempts[0].passed is False
    assert lenient.case("a").attempts[0].passed is True
    assert lenient.case("a").attempts[0].score == 0.75
    assert [score.name for score in lenient.case("a").attempts[0].failed_checks()] == ["half"]


# -- statistics ---------------------------------------------------------------------------------


async def test_a_case_is_a_pass_rate_with_an_interval() -> None:
    suite = Suite(
        "s",
        cases=[
            EvalCase("always", expect=[checks.status()], fixtures={"cost": 0.01, "latency": 100}),
            EvalCase("half", expect=[is_right()], fixtures={"cost": 0.03, "latency": 300}),
        ],
        runs=10,
    )

    class Half(Recorder):
        async def run(self, case: EvalCase, env: EvalEnv) -> Outcome:
            outcome = await super().run(case, env)
            if case.id == "half" and env.attempt % 2 == 0:
                outcome.output = "right"
            return outcome

    result = await run_suite(suite, Half())
    always, half = result.case("always"), result.case("half")

    assert (always.passes, always.runs, always.pass_rate) == (10, 10, 1.0)
    assert (half.passes, half.runs, half.pass_rate) == (5, 10, 0.5)
    assert always.interval == pytest.approx((0.7225, 1.0), abs=1e-4)
    assert half.interval == pytest.approx((0.2366, 0.7634), abs=1e-4)
    assert half.failures() == {"output": 5}
    assert (half.mean_score, half.mean_cost_usd, half.mean_latency_ms) == (0.5, pytest.approx(0.03), 300.0)
    assert (result.passes, result.runs, result.pass_rate) == (15, 20, 0.75)
    assert result.interval == pytest.approx((0.5313, 0.8881), abs=1e-4)
    assert result.total_cost_usd == pytest.approx(0.4)
    assert (result.errors, result.pending, result.hard_failures) == (0, 0, 0)
    with pytest.raises(KeyError):
        result.case("missing")


def test_an_empty_case_has_no_rate() -> None:
    case = CaseResult(case_id="a")

    assert (case.runs, case.passes, case.pass_rate, case.mean_score) == (0, 0, 0.0, 0.0)
    assert (case.mean_cost_usd, case.mean_latency_ms) == (0.0, 0.0)
    assert case.interval == (0.0, 1.0)
    assert SuiteResult(suite="s").pass_rate == 0.0


def test_pending_attempts_are_not_counted_either_way() -> None:
    pending = Score(name="human", value=0.0, passed=False, pending=True, review_id="review_1")
    case = CaseResult(
        case_id="a",
        attempts=[
            AttemptResult(attempt=1, passed=True, score=1.0),
            AttemptResult(attempt=2, passed=None, score=1.0, scores=[pending]),
            AttemptResult(attempt=3, passed=False, score=0.0, hard_failed=True),
        ],
    )

    assert (case.runs, case.passes, case.pending, case.hard_failures) == (2, 1, 1, 1)
    assert case.pass_rate == 0.5
    assert case.attempts[1].pending
    assert case.attempts[1].failed_checks() == []


async def test_the_summary_is_a_table() -> None:
    suite = Suite(
        "s",
        cases=[
            EvalCase("always", expect=[checks.status()]),
            EvalCase("a-longer-name", expect=[is_right(), checks.no_leak("ok")]),
        ],
        runs=3,
    )

    result = await run_suite(suite, Recorder())

    assert result.summary().splitlines() == [
        "case           passed  rate   95% interval   failed checks",
        "always          3/3    100%   0.44 to 1.00",
        "a-longer-name   0/3      0%   0.00 to 0.56   no_leak (3), output (3)",
        "all             3/6     50%   0.19 to 0.81",
        "3 attempts failed a hard check",
    ]


# -- files --------------------------------------------------------------------------------------


async def test_a_result_survives_being_saved_and_loaded(tmp_path: Path) -> None:
    suite = Suite("s", cases=[EvalCase("a", expect=[is_right()], tags=("t",), description="A case.")], runs=2)
    result = await run_suite(suite, with_case(flaky(2)), metadata={"commit": "abc"})

    path = result.save(tmp_path / "out" / "result.json")
    loaded = SuiteResult.load(path)

    assert loaded == result
    assert loaded.schema_version == "honeyguide.eval-result/v1"
    assert loaded.case("a").description == "A case."
    assert SuiteResult.from_json(result.to_json(indent=None)) == result
    with pytest.raises(ConfigurationError, match="cannot read"):
        SuiteResult.load(tmp_path / "missing.json")
    (tmp_path / "bad.json").write_text('{"suite": 5}', encoding="utf-8")
    with pytest.raises(ConfigurationError, match="is not an eval result"):
        SuiteResult.load(tmp_path / "bad.json")


async def test_a_very_long_output_is_cut_in_the_result() -> None:
    suite = Suite("s", cases=[EvalCase("a", fixtures={"output": "x" * 50_000})])

    result = await run_suite(suite, Recorder())

    kept = result.case("a").attempts[0].output
    assert len(kept) < 21_000
    assert kept.endswith("… (cut, 50002 characters)")


def traced(case: EvalCase, env: EvalEnv) -> Outcome:
    run = RunRecord(
        run_id=f"run_{case.id}_{env.attempt}",
        tenant_id="acme",
        principal=Principal(id="eval", kind="service"),
        workflow="w",
        workflow_version="1",
        status=RunStatus.COMPLETED,
        input={},
        result={"answer": "right" if env.attempt == 1 else "wrong"},
        created_at=1.0,
        updated_at=2.0,
    )
    return Outcome.from_trace(Trace(run=run, events=[]))


@pytest.mark.parametrize(
    ("save_traces", "expected"),
    [("failed", ["a_b.2.json"]), ("all", ["a_b.1.json", "a_b.2.json"]), ("none", [])],
)
async def test_traces_of_attempts_are_saved(tmp_path: Path, save_traces: Any, expected: list[str]) -> None:
    suite = Suite(
        "s",
        cases=[EvalCase("a:b", expect=[checks.output(path="answer", equals="right")])],
        runs=2,
        scope="acme",  # type: ignore[arg-type]
    )

    result = await run_suite(
        suite, with_case(traced), traces_dir=tmp_path / "traces", save_traces=save_traces
    )

    folder = tmp_path / "traces"
    assert (
        sorted(path.name for path in folder.glob("*.json")) == expected if expected else not folder.exists()
    )
    files = [attempt.trace_file for attempt in result.case("a:b").attempts]
    assert [Path(file).name if file else None for file in files] == [
        "a_b.1.json" if "a_b.1.json" in expected else None,
        "a_b.2.json" if "a_b.2.json" in expected else None,
    ]
    if expected:
        saved = Trace.from_json((folder / expected[-1]).read_text(encoding="utf-8"))
        assert saved.run.run_id == "run_a:b_2"


async def test_every_case_has_trace_files_of_its_own(tmp_path: Path) -> None:
    ids = ["a:b", "a_b", "A_B", "a_b-2", "x" * 300]
    suite = Suite("s", cases=[EvalCase(id) for id in ids], scope="acme")  # type: ignore[arg-type]

    result = await run_suite(suite, with_case(traced), traces_dir=tmp_path, save_traces="all")

    saved = {case.case_id: Path(str(case.attempts[0].trace_file)) for case in result.cases}
    assert [saved[id].name for id in ids[:4]] == [
        "a_b.1.json",
        "a_b-2.1.json",
        "A_B-3.1.json",
        "a_b-2-2.1.json",
    ]
    for id, file in saved.items():
        assert Trace.from_json(file.read_text(encoding="utf-8")).run.run_id == f"run_{id}_1"
    # A case has the same file when only some of the cases are run.
    alone = await run_suite(suite, with_case(traced), traces_dir=tmp_path, save_traces="all", cases=["a_b"])
    assert alone.case("a_b").attempts[0].trace_file == str(saved["a_b"])


async def test_without_a_folder_no_trace_is_saved() -> None:
    result = await run_suite(Suite("s", cases=[EvalCase("a")]), with_case(traced), save_traces="all")

    assert result.case("a").attempts[0].trace_file is None
