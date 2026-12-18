"""Replay a recorded run, and fork it to ask "what if the model had answered differently?".

A trace holds the result of every call a run made. Replaying a run executes the same
workflow code again and serves those calls from the trace instead of making them. Nothing
reaches a model or a tool, so a replay is fast, free and gives the same result every time.
That makes a recorded run a regression test for workflow code.

Run it from the repository root::

    uv run python examples/quickstart/replay_a_run.py
"""

from __future__ import annotations

import asyncio

from agent_with_tools import build_graph, scripted_model

from honeyguide.core import ModelResponse, Scope
from honeyguide.runtime import RecordedReplay, Runtime


async def main(database_url: str = "sqlite://") -> None:
    model = scripted_model()
    runtime = await Runtime.open(database_url, model=model)
    await runtime.migrate()
    runtime.register(build_graph())
    scope = Scope.system("acme")

    # --8<-- [start:replay]
    # 1. A normal run. Its trace is the recording.
    original = await runtime.run("support", {"ticket": "I was charged twice for order A-100."}, scope=scope)
    recording = await runtime.trace(original.run_id)
    print(f"recorded: {len(recording.calls())} calls, of which {len(model.calls)} reached the model")

    # 2. Replay it. Every call is served from the recording, so the model is not asked again.
    replay = RecordedReplay(recording)
    replayed = await runtime.run("support", recording.run.input, scope=scope, mode="replay", replay=replay)
    replayed_trace = await runtime.trace(replayed.run_id)
    print(f"replay:   {replayed.status.value}, {replay.stats.served} calls served from the recording")
    print(f"          same path and results: {recording.first_divergence(replayed_trace) is None}")
    print(f"          model calls made so far: {len(model.calls)}")

    # 3. Fork it. Replace the result of the first call (position 0) and continue from there.
    direct_answer = ModelResponse(
        content='{"category": "question", "priority": "low", "reply": "Which order do you mean?"}'
    )
    fork = RecordedReplay(recording, overrides={0: direct_answer})
    forked = await runtime.run("support", recording.run.input, scope=scope, mode="replay", replay=fork)
    forked_trace = await runtime.trace(forked.run_id)
    print(f"fork:     {forked.status.value}, triage {(forked.result or {}).get('triage')}")
    divergence = recording.first_divergence(forked_trace)
    print(f"          differs from the recording at: {divergence.describe() if divergence else 'nowhere'}")
    # --8<-- [end:replay]

    await runtime.close()


if __name__ == "__main__":
    asyncio.run(main())
