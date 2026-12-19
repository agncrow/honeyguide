# Roadmap

This page says what comes next for Honeyguide. It is a plan, not a promise: there are no
dates, and the order can change. The [status page](../status.md) says what is available
today, and the [changelog](changelog.md) what changed in each release.

The plan follows the same rule as the framework: the five areas, durable workflows, safe
actions, memory, evaluation and model routing, get equal weight.

## Now

**Less time per step.** Under load on four cores, the framework now adds 11 to 22 ms per
step at the median in the [load tests](../deployment/load-tests.md), down from 58 to
209 ms, and 21 to 65 ms at the 95th percentile, where it aims for under 10 ms.
[Where the time goes](../deployment/load-tests.md#where-the-time-goes) says what is
left: Python work for each event, two round trips for each call, and in the lead
assignment the action plane, whose cap checks count every recent write of a tenant while
they hold a lock for it.

## Next

Planned for the coming releases. The status page lists both as not available yet.

**Adapters for other agent frameworks.** Safe actions and evaluation can be called from
code outside a Honeyguide workflow today. Ready-made adapters will let an agent written
with LangGraph, Pydantic AI or the OpenAI Agents SDK send its writes through the action
plane and its runs into an eval suite.

**A gateway service in Go.** The gateway service for model calls is written in Python. A
Go service with the same interface is for deployments with many workers that have to
share limits, budgets and provider keys. Code switches to it by configuration.

## Later

Considered and not scheduled. If one of them matters to you, say so in an
[issue](https://github.com/agncrow/honeyguide/issues/new/choose), with what you would use
it for.

<div class="hg-compare" markdown>

| Area | What is missing today |
|---|---|
| Durable workflows | An HTTP API and an event stream for runs. Nodes and steps written as plain functions; today they are `async def`. Pruning the journal of runs that ended long ago. A journal on another durable execution engine, such as Temporal or DBOS. |
| Safe actions | Connectors to more systems, and tests against live systems rather than mocked ones. Deletes, and writes that change several records at once. A screen for approvals. |
| Memory and retrieval | A screen for reviewing writes to memory, which is an API today. |
| Evaluation | Comparing two versions of a workflow on live traffic. Suites run before a release today. |
| Model routing | Adapters for more model APIs, and checks against the live services rather than recorded exchanges. |
| Agents and tools | Tools from MCP servers. Images in a model request, and streaming answers inside a workflow. |

</div>

## Done recently

- **Shared commits** (19 December 2026, after 0.1.1): the writes of many runs share one
  commit, a write is one round trip, and runs no longer move in step in one worker. With
  500 runs open on the load-test machine, the time per step fell from 209 to 14 ms at the
  median, and with 1,000 open the machine carried 307 runs a second, where 0.1.1 managed
  about 130. See [Load tests](../deployment/load-tests.md#before-and-after).
- **Load tests** (19 December 2026): up to 5,000 runs at once on four workers and one
  Postgres database, and workers killed under load, with no run lost or finished twice.
  The [results](../deployment/load-tests.md) include two bugs the tests found, fixed in
  0.1.1.
- **0.1.1** (19 December 2026): a durable run with nothing to set up and versioned
  documentation, described below, a [crash demo](../examples/crash-demo.md) that runs
  after `pip install honeyguide`, and fuller pages on PyPI. The
  [changelog](changelog.md) lists every change.
- **A durable run with nothing to set up**: `Runtime.open()` keeps the journal in a SQLite
  file that it creates itself, with no database server, no migration step and no tenant
  to name. See the [quickstart](../getting-started/quickstart.md).
- **Versioned documentation**: the version menu at the top of each page switches between
  the documentation of each release and that of the code on `main`.
- **0.1.0, the first release** (18 December 2026): all five areas on one runtime and one
  journal, seven packages on [PyPI](https://pypi.org/project/honeyguide/).

## Before 1.0

Honeyguide is before 1.0. Until then a minor version may change a public interface, and
the changelog says so when one does. The records described in the [RFCs](../rfcs/index.md)
follow the stability rules given there.

## Asking for something

Open a [GitHub issue](https://github.com/agncrow/honeyguide/issues/new/choose) with what
you are building and what is in the way. Outside pull requests are not accepted at this
time; [Help and contributing](help.md) says how to ask for access.
