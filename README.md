<p align="center"><img src="assets/honeyguide.svg" width="128" alt="Honeyguide"></p>

# Honeyguide

An open-source framework for reliable AI agents: durable orchestration, governed
write-back, evaluation, memory and model routing, all on one journal.

A honeyguide is a bird that leads others to honey.

The first release is being built. See `docs/` for the design and status.

## Where Honeyguide fits

Honeyguide is a complete agent framework for Python. You write your agents directly
against it, and you do not need LangChain or LangGraph underneath. It sits at the same
layer as LangGraph, Pydantic AI and the OpenAI Agents SDK.

What is different is how much of the stack it covers. An agent that runs in production
needs more than an orchestration library, and teams usually assemble the rest from
separate tools. Honeyguide provides those parts as one runtime:

| What a production agent needs | A typical stack today | In Honeyguide |
|---|---|---|
| Multi-agent orchestration that survives crashes and restarts | An agent framework such as LangGraph, plus a durable execution engine such as Temporal | `honeyguide-core` and `honeyguide-runtime` |
| Safe writes to live systems | Custom code, written again by each team | `honeyguide-actions` |
| Evaluation, regression tests and trace debugging | A separate service such as LangSmith | `honeyguide-evals` |
| Memory and retrieval | A vector database and glue code | `honeyguide-context` |
| Model routing across providers | A gateway such as LiteLLM | `honeyguide-routing` |

Every part records into the same journal in Postgres, so one record of a run serves as
its durability log, its audit trail, its trace and its evaluation case. Postgres is the
only service Honeyguide requires.

Honeyguide is aimed at agents that change real business systems, such as a CRM, a billing
system or a ticketing system, where a duplicated or wrong write has a cost. For an
assistant that only reads and answers, a lighter framework is enough.

If you already use another framework, you do not have to migrate to benefit. The
write-back and evaluation packages are designed to run on their own next to it. Adapters
for LangGraph, Pydantic AI and the OpenAI Agents SDK are planned and are not part of the
first release.

## Licence

Honeyguide is licensed under either of the MIT licence ([LICENSE-MIT](LICENSE-MIT)) or the
Apache licence, version 2.0 ([LICENSE-APACHE](LICENSE-APACHE)), at your option.

## Contributing

Outside pull requests are not accepted at this time. See [CONTRIBUTING.md](CONTRIBUTING.md)
for how to ask for access.
