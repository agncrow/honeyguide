# honeyguide.runtime

Durable execution of workflows: the runtime, its settings, one agent without a graph,
workers, replay and the test helpers.

```python
from honeyguide.runtime import RecordedReplay, Runtime, RuntimeSettings, Worker, run_agent
```

## The runtime

::: honeyguide.runtime.runtime.Runtime

::: honeyguide.runtime.context.RuntimeSettings

## One agent without a graph

::: honeyguide.runtime.single.run_agent

::: honeyguide.runtime.single.AgentRunState

## Workers

::: honeyguide.runtime.worker.Worker

## Replay

::: honeyguide.runtime.replay.RecordedReplay

::: honeyguide.runtime.replay.ReplayStats

## Test helpers

::: honeyguide.runtime.testing.resume_after_crash

`crash_at` and `SimulatedCrash` can be imported from here too. They are described with the
[core test helpers](core.md#test-helpers).
