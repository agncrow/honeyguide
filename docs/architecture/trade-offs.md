# Design trade-offs

Every design choice in Honeyguide buys something and costs something. This page lists
the main ones, so you can judge whether the costs fit your system. The
[design article](https://www.aggnr.com/honeyguide-agent-framework) explains the
reasoning at more length.

## Execution

| Choice | What it gives | What it costs |
|---|---|---|
| A library, not a server | Nothing to operate besides the database. Workflows are ordinary Python. | Every process that runs workflows needs the code and the database. Runs over HTTP need [`honeyguide serve`](../guides/server.md) as one more process. |
| A journal entry for every call | A run resumes exactly where it stopped, and the same record serves audit, debugging, replay and evaluation. | Two entries per call and one checkpoint per cycle: more writes than an engine that only saves state, and a table that grows with every run until [`honeyguide prune`](../guides/commands.md#prune) deletes what ended long ago. |
| Writes of many runs share a commit | On Postgres, a busy worker makes one round trip and one commit for the writes its runs make at the same moment, so the time per step stays low as runs are added. | A write waits while the batch before it is in flight, usually one round trip. A commit that fails, for example on a dropped connection, fails every write in it. |
| Started events wait for the next write | `run.started`, `superstep.started` and `node.started` cost no round trip of their own. | They reach the journal up to about 50 ms after they happened, and a worker that dies before writing them loses them. |
| Calls that run at least once | A crash never loses work, and nothing has to know whether a call finished. | A call that was in flight runs again, so steps and tools have to be safe to repeat, or be marked `idempotent=False`, which escalates instead. |
| Leases with fencing tokens | No lock service and no coordinator: the database decides who owns a run, and a worker that lost its lease cannot write. | Ownership is not exclusive execution. A stalled worker can still run code that another worker is running too, and a dead worker's runs wait for its lease to expire, 30 seconds by default, and then for the next look for such runs, every 5 seconds or so. |
| Workers that poll | No message broker. A worker that dies loses nothing. | A run can wait up to 75 ms by default before a worker sees it (the poll interval of 50 ms, varied by half either way), and each worker looks at the queue about 20 times a second even when it is empty. In the [load tests](../deployment/load-tests.md), four idle workers kept 2% of a core of Postgres busy. |
| Deterministic nodes | A node can be executed again and reach the same point, which is what resume and replay rest on. | Time, randomness and I/O have to go through the context, and changed code under a run in flight raises `NonDeterminismError` instead of guessing. |

## Data

| Choice | What it gives | What it costs |
|---|---|---|
| One database for everything | Transactions across the journal, the ledger and memory. One thing to back up and secure. | The database carries the whole load. In the [load tests](../deployment/load-tests.md), Postgres needed about as much CPU as all the workers together. |
| The same SQL on SQLite and Postgres | Scripts, tests, examples and small services on one machine run on SQLite without a server, on the same code paths as production. | Timestamps are stored as numbers and JSON as text or `jsonb`, not in Postgres-specific types. SQLite has one writer at a time and no row-level security or vector index, so a service with many workers or tenants needs Postgres. |
| Row-level security for memory only | A second line of defence where retrieval meets text from many tenants. | Runs and actions rely on the scope the code passes. |

## Writes to other systems

| Choice | What it gives | What it costs |
|---|---|---|
| Agents propose, the action plane writes | One place for validation, policy, approval, guards and the audit trail. A model can call only the tools and actions you register. | Every write is declared as an action with its fields and rules, which is more work than calling an API from a tool. The runtime cannot stop a tool from calling such an API, so keeping writes out of tools is a rule your code keeps. |
| Outcomes settled by reading the target | Works with targets that offer little: a lost response is checked, not repeated blindly. | Protection depends on what the target offers. Without idempotency keys or conditional writes, a stalled worker can write twice, and an outcome the record cannot tell goes to a person. |
| Approval bound to the exact change | A person approves what will be written, not a description of it. | A record that changed in the meantime means asking the person again. |
| Reads before and after each write | The change is previewed against the current record and verified after the write. | Two reads per write at least, which counts against the target's rate limits. |

## Models

| Choice | What it gives | What it costs |
|---|---|---|
| Routing as a library in each process | No extra service to run. Fallbacks, budgets and caches work out of the box. | Cool-downs, circuit breakers and caches are per process, unless the workers share the gateway service. |
| A catalog you own | Prices, quality figures and requirements are yours to set and check. | Prices are not read from providers. A model without a price costs nothing as far as a budget in money can tell. |
| Scripted models in tests and documentation | Every example and test runs without a key and prints the same every time. | The provider adapters are tested against recorded HTTP exchanges. Only the Claude adapter also runs against the live service, every night. |
| Python only | One language for workflows, agents, policies, checks and tests. | A gateway service in another language is planned and is not available. |
