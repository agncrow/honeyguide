# Tutorials

Each tutorial adds one capability to a small workflow, runs it, and explains what
happened. They need no database server and no API key, and every command prints what the
page shows: the output of each example is recorded in the repository and checked by the
test suite on every commit.

Start with [Getting started](../getting-started/index.md) if you have not installed
Honeyguide yet.

| Tutorial | Target time | What it shows |
|---|---|---|
| [Crash recovery](crash-recovery.md) | 10 minutes | A worker process is killed in the middle of a run, and another one finishes it. |
| [Human-in-the-loop](human-in-the-loop.md) | 10 minutes | A run waits for a person's answer for up to three days, and holds no worker while it waits. |
| [Safe actions](safe-actions.md) | 15 minutes | A workflow changes a record in a CRM: once, within its rules, and with a person's approval where policy asks for one. |
| [Memory and retrieval](memory.md) | 10 minutes | A workflow retrieves passages from memory, each with its source and its trust label. |
| [Model routing](model-routing.md) | 10 minutes | A router chooses a model for a call from a catalog, and says why. |
| [Multi-agent workflow](multi-agent.md) | 10 minutes | One agent qualifies a lead and hands it to another with a typed handoff. |
| [Evaluate an agent](evaluation.md) | 10 minutes | An agent is run on a suite of cases, ten times each, and a gate decides on the result. |

The times are targets for a first read, not measurements.

## A learning path

To learn Honeyguide from the start, read the pages in this order. Each row names the
concepts it introduces and the API it uses, so you can look them up as you go.

| # | Step | Read | Concepts | API |
|---|---|---|---|---|
| 1 | Install | [Installation](../getting-started/installation.md) | | |
| 2 | A first workflow | [Five-minute quickstart](../getting-started/quickstart.md) | [Workflow, node, state](../getting-started/concepts.md#the-workflow) | [`Graph`](../reference/core.md#honeyguide.core.graph.Graph), [`Runtime`](../reference/runtime.md#honeyguide.runtime.runtime.Runtime) |
| 3 | A first agent | [First agent](../getting-started/first-agent.md) | [Agent, tool, budget](../getting-started/concepts.md#what-a-node-does) | [`Agent`](../reference/core.md#honeyguide.core.agent.Agent), [`AgentResult`](../reference/core.md#honeyguide.core.agent.AgentResult) |
| 4 | Tools and structured answers | [Agents and tools](../guides/agents.md#tools) | [Trust label](../getting-started/concepts.md#running) | [`tool`](../reference/core.md#honeyguide.core.tools.tool) |
| 5 | Durable execution | [Crash recovery](crash-recovery.md), then [Human-in-the-loop](human-in-the-loop.md) | [Call, step, pause and resume](../getting-started/concepts.md#what-a-node-does), [the journal](../architecture/journal.md) | [`Context`](../reference/core.md#honeyguide.core.context.Context), [`step`](../reference/core.md#honeyguide.core.step.step) |
| 6 | Safe actions | [Safe actions](safe-actions.md) | [Action, connector](../getting-started/concepts.md#what-a-node-does) | [`ActionPlane`](../reference/actions.md#honeyguide.actions.plane.ActionPlane) |
| 7 | Memory and retrieval | [Memory and retrieval](memory.md) | [Memory, trust label](../getting-started/concepts.md#what-a-node-does) | [`Memory`](../reference/context.md#honeyguide.context.memory.Memory) |
| 8 | Model routing and real models | [Model routing](model-routing.md), then [Model providers](../guides/real-models.md) | [Router and catalog](../getting-started/concepts.md#evaluation-and-routing), [budget](../getting-started/concepts.md#running) | [`Router`](../reference/routing.md#honeyguide.routing.router.Router) |
| 9 | Multi-agent workflows | [Multi-agent workflow](multi-agent.md) | [Handoff](../getting-started/concepts.md#what-a-node-does) | [`Handoff`](../reference/core.md#honeyguide.core.handoff.Handoff) |
| 10 | Evaluation | [Evaluate an agent](evaluation.md) | [Trace, replay](../getting-started/concepts.md#records), [eval suite, gate](../getting-started/concepts.md#evaluation-and-routing) | [`run_suite`](../reference/evals.md#honeyguide.evals.runner.run_suite) |
| 11 | Production deployment | [Deployment](../deployment/index.md), then [Reliability guarantees](../architecture/guarantees.md) | [Worker, lease](../getting-started/concepts.md#running) | [`Worker`](../reference/runtime.md#honeyguide.runtime.worker.Worker) |
