# Getting started

This section takes you from an empty directory to a running agent. Nothing in it needs a
database server or an API key: the examples use a SQLite file, a scripted model and the
simulated CRM that ships with Honeyguide.

## The path

| Step | Target time | What you have at the end |
|---|---|---|
| [Installation](installation.md) | 2 minutes | Honeyguide in a virtual environment, and the examples |
| [Five-minute quickstart](quickstart.md) | 5 minutes | A workflow that ran, and the journal of what it did |
| [First agent](first-agent.md) | 10 minutes | An agent with a tool, a validated, structured answer and a budget, on a scripted or a real model |
| [Core concepts](concepts.md) | 5 minutes | The vocabulary the rest of the documentation uses |

The times are targets for a first read. They were not measured with readers.

## After that

For a project of your own, [`honeyguide new`](../guides/commands.md#new) writes one to
start from, with tests that pass. The [tutorials](../tutorials/index.md) each add one
capability to what you have built.
[A learning path](../tutorials/index.md#a-learning-path) puts every page in order, from
the first workflow to production, with the concepts and the API each one uses.


- [Crash recovery](../tutorials/crash-recovery.md) kills a worker in the middle of a run.
- [Human-in-the-loop](../tutorials/human-in-the-loop.md) pauses a run until a person answers.
- [Safe actions](../tutorials/safe-actions.md) changes a record in another system.
- [Memory and retrieval](../tutorials/memory.md) gives a workflow something to read.
- [Model routing](../tutorials/model-routing.md) chooses a model for each call.
- [Multi-agent workflow](../tutorials/multi-agent.md) hands work from one agent to another.
- [Evaluate an agent](../tutorials/evaluation.md) measures a pass rate and puts a gate on it.

!!! note "An early release"
    This documentation describes Honeyguide 0.3.0, an early release. The
    [status page](../status.md) lists what is available, what is not, and the known
    limits.
