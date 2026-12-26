# FAQ

## Do I need LangChain or LangGraph?

No. Honeyguide has its own graphs, agents, tools and model adapters, and does not depend
on either. Its graph API will look familiar to someone who knows LangGraph.

Safe actions and evaluation can also be called from code outside a Honeyguide
workflow, so an agent written with another framework can send its writes through the
action plane. `SafeActions` does it for the tools of a LangGraph or LangChain agent, as
[Use with LangGraph and LangChain](../guides/langgraph.md) shows; it is on `main` and comes
with the next release. Ready-made drop-ins for Pydantic AI and the OpenAI Agents SDK are
planned.

## Where does Honeyguide sit?

It is the framework your agents and workflows are written in, together with what they
need around them: a durable runtime, governed writes to systems of record, memory, model
routing and evaluation. Below it are the model providers; beside it are your systems of
record. All of it runs in your processes on your database.
[System overview](../architecture/index.md) has the picture.

## Is it ready for production?

It is a first release. Its tests check correctness on SQLite and Postgres, with killed
workers, injected failures and planted instructions. It has been load-tested on one
machine, as [Load tests](../deployment/load-tests.md) describes, and it has not run in
production yet. The [status page](../status.md) lists what is in 0.3.0,
what is not, and the known limits, and the [roadmap](roadmap.md) what comes next.

## Is there a server to run?

No. Honeyguide is a library that your application and your workers import. To start, it
needs no service at all: runs are kept in a SQLite file that it sets up itself. In
production, Postgres is the only service it needs. A gateway service for model calls, the
[HTTP API](../guides/server.md) for runs and approvals, and the
[governed MCP proxy](../guides/mcp.md) are optional.
[Deploying Honeyguide](../deployment/index.md) shows the parts.

## Which databases does it support?

SQLite, which needs no server and keeps runs durable on one machine, and Postgres, for a
service with many workers, several machines or many tenants. Both run the same code.
pgvector is optional and gives memory vector search inside Postgres.
[Database](../deployment/database.md#postgres-and-sqlite) compares them.

## Which models can I use?

Claude, through the Anthropic SDK, on the Claude API or through Amazon Bedrock and
Vertex AI, and any server that speaks the OpenAI chat format, which covers OpenAI, Gemini,
many other hosted services and local model servers. The quickest way is a name such as
`model="anthropic:claude-opus-5-5"` or `"openai:<model>"`. An adapter of your own is a
small class. On every commit the adapters are tested against recorded and stand-in
exchanges, and live tests check them against the real APIs when the keys are set;
[Model providers](../guides/real-models.md) explains what to check before you rely on one.

## Does my code have to be async?

No. A tool can be a plain function, which runs in a worker thread, and
`agent.run_sync(...)` runs an agent from code that is not async. Nodes and steps of a
workflow may be [plain functions](../guides/workflows.md#plain-functions) too: a plain
node runs in a worker thread and calls the context without `await`, and it is journaled
and resumed like an async one. Only calls side by side need an async node.

## What happens when a worker crashes?

Another worker takes the run over and continues from the journal. A call whose result
was recorded is not made again, and a call that was in flight is made again. A write to
another system that goes through a safe action is checked against the target before it
is sent again, so a dying worker does not cause a second write.
[Reliability guarantees](../architecture/guarantees.md) lists each rule, what it depends
on, and the test behind it.

## Can a model talk its way past the controls?

It can be talked into proposing things, which is why it only proposes. Who a run acts for
is fixed by your code, policy is deterministic, and text from outside the tenant keeps a
label that makes a person approve the changes it influenced. The
[security model](../architecture/security.md) has the details.

## Does Honeyguide send data anywhere?

Only where you point it: the model providers, connectors, policy servers, gateway
service, webhooks, Slack channel and OpenTelemetry collector you configure. It has no
telemetry of its own. Traces stay in your database unless you export them or set an
OpenTelemetry endpoint.

## How do I install it?

From PyPI: `pip install honeyguide`. To run the examples and tutorials, clone the
repository and run `uv sync`. [Installation](../getting-started/installation.md) shows
both, and the extras for Postgres, Cedar and Claude.

## Can I contribute?

Bug reports, feature requests and questions are welcome as issues. Outside pull requests
are not accepted for now; [Help and contributing](help.md) says how to ask for access.

## Which license is it under?

Either MIT or Apache 2.0, at your choice.
