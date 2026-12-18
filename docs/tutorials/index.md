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
| [Human in the loop](human-in-the-loop.md) | 10 minutes | A run waits for a person's answer for up to three days, and holds no worker while it waits. |
| [Safe actions](safe-actions.md) | 15 minutes | A workflow changes a record in a CRM: once, within its rules, and with a person's approval where policy asks for one. |
| [Memory and retrieval](memory.md) | 10 minutes | A workflow retrieves passages from memory, each with its source and its trust label. |
| [Model routing](model-routing.md) | 10 minutes | A router chooses a model for a call from a catalog, and says why. |
| [Multi-agent workflow](multi-agent.md) | 10 minutes | One agent qualifies a lead and hands it to another with a typed handoff. |
| [Evaluate an agent](evaluation.md) | 10 minutes | An agent is run on a suite of cases, ten times each, and a gate decides on the result. |

The times are targets for a first read, not measurements.
