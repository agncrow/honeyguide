# Roadmap

This page says what comes next for Honeyguide. It is a plan, not a promise: there are no
dates, and the order can change. The [status page](../status.md) says what is available
today, and the [changelog](changelog.md) what changed in each release.

The plan follows the same rule as the framework: the five areas, durable workflows, safe
actions, memory, evaluation and model routing, get equal weight.

## Now

**The pieces of 0.2.0 against the real services.** The Claude adapter runs against the live
Claude API every night. The other model adapters, the Salesforce connector, approvals in
Slack and the governed MCP proxy are tested against stand-ins only: recorded exchanges, a
mocked org, a mocked Slack API and the MCP SDK's own client. Running them against the real
services, and with a few teams that use them, comes first.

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
code outside a Honeyguide workflow today, and an agent on any framework that speaks MCP
can send its tool calls through the [governed proxy](../guides/mcp.md). Since 0.4.0,
`SafeActions` puts the tools of a LangGraph or LangChain agent behind the action plane
([Use with LangGraph and LangChain](../guides/langgraph.md)). Drop-ins for Pydantic AI and
the OpenAI Agents SDK would do the same for their tools, and send their runs into an eval
suite.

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
| Durable workflows | Pruning on a schedule, inside the worker; today it is a command. A journal on another durable execution engine, such as Temporal or DBOS. |
| Safe actions | Connectors to more systems. Writes across several systems in one action; one action writes to one system today. |
| Memory and retrieval | A screen for reviewing writes to memory, which is an API today. |
| Evaluation | Comparing two versions of a workflow on the same live traffic. Live evals score a sample of production runs today. Alerts when a live pass rate drops, and people reviewing live runs. |
| Model routing | Adapters for more model APIs. |
| Agents and tools | Images in a model request, and streaming answers inside a workflow. Resources and prompts of MCP servers; only their tools are used today. |
| Operations | An event when an approval escalates. Sign-in to the HTTP API with single sign-on, rather than through a proxy in front of it. |

</div>

## Done recently

- **0.4.1** (27 December 2026): fixes for the [LangChain and LangGraph](../guides/langgraph.md)
  drop-in, from a second review and from harder use. The
  [status page](../status.md#new-in-041) says what changed.
- **0.4.0** (26 December 2026): `SafeActions` puts the tools of the agent you have behind
  the action plane, with a drop-in for [LangChain and LangGraph](../guides/langgraph.md)
  tools, and fixes from a review of the whole code base and from stress tests with killed
  workers and cut connections. The [status page](../status.md#new-in-040) lists them.
- **0.3.0** (20 December 2026): nodes and steps as
  [plain functions](../guides/workflows.md#plain-functions), project templates with
  `honeyguide new`, answer checks for agents, hooks around model calls that keep personal
  data from the model, deletes and actions that write several records, a hash chain over
  the action ledger with `honeyguide ledger verify`, workflows as tools of the MCP proxy,
  and [live evals](../guides/evals.md#evals-on-live-traffic) on a sample of production
  runs. The [status page](../status.md#new-in-030) lists them.
- **0.2.0** (20 December 2026): Honeyguide in front of other programs. The tools of MCP
  servers for agents, and a [governed MCP proxy](../guides/mcp.md) that puts any MCP
  client's writes behind policy and approval. An [HTTP API](../guides/server.md) for runs
  and approvals, with run events, signed webhooks, approvals in Slack and a page for
  them. Journal pruning, traces sent to OpenTelemetry, Claude through Amazon Bedrock and
  Vertex AI, Gemini, a Salesforce connector that gets its own tokens, nightly tests
  against the live APIs, and a [security and compliance mapping](../architecture/compliance.md).
- **0.1.2** (19 December 2026): less time per step. The writes of many runs share one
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
