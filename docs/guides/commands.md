# The command line

The `honeyguide` command is installed with the `honeyguide` package. It does three kinds
of work:

| Work | Commands |
|---|---|
| Start a project | [`new`](#new) |
| Operate an application | [`db migrate`](#db), [`run`](#run), [`worker`](#worker), [`runs`](#runs), [`signal`](#signal), [`approvals`](#approvals), [`kill-switch`](#kill-switch), [`ledger`](#ledger) |
| Look at what a run did | [`trace`](#trace), [`replay`](#replay) |
| Evaluate before a release | [`eval`](#eval) |

Every command explains itself with `--help`, and `honeyguide --version` prints the
version. In a clone of the repository, put `uv run` in front: `uv run honeyguide --help`.

The output on this page is from real sessions. Ids and times will differ on your machine.

## Your application and the database { #setup }

Most commands work on a database, and some of them need your code as well.

| Option | Environment variable | What it names |
|---|---|---|
| `--db URL` | `HONEYGUIDE_DATABASE_URL` | The database: `postgresql://user:password@host/name` or `sqlite:///file.db`. When neither is given, the file `honeyguide.db` in the current folder, which is where `Runtime.open()` keeps runs when it is given no database. |
| `--schema NAME` | `HONEYGUIDE_DATABASE_SCHEMA` | The Postgres schema that holds the tables. It is created when it does not exist. |
| `--app MODULE:ATTRIBUTE` | `HONEYGUIDE_APP` | Your application. |

Prefer the environment variable for the database: a password in an option can be read
in the process list. Without either, a command that finds no `honeyguide.db` in the
current folder says so instead of creating an empty one; only `honeyguide db migrate`
creates it.

An option that names something cannot be empty. When a shell variable is not set,
`honeyguide kill-switch release --tenant "$TENANT"` ends with exit code 2: it does not
release the switch that covers every tenant.

The application is a function that takes the opened database and returns a `Runtime`
with your workflows registered. It may be an `async` function. This is the application
of the first session on this page, `examples/commands/refunds.py`, without its imports:

```python
--8<-- "examples/commands/refunds.py:workflow"
```

```python
--8<-- "examples/commands/refunds.py:app"
```

An application that writes to other systems returns an object with a `runtime` and a
`plane` attribute instead, as `build_app` of the
[reference application](../examples/lead-assignment.md) does. The command then
uses that action plane for approvals and for the housekeeping a worker does.

The folder the command is run in is importable, so `refunds:build_app` finds
`refunds.py` next to you. The commands that execute your code need the application:
`run`, `worker` and `replay`. The others look at the database and work without it.

```console
$ cd examples/commands
$ export HONEYGUIDE_APP=refunds:build_app
$ export HONEYGUIDE_DATABASE_URL=sqlite:///refunds.db
```

### Exit codes

| Code | Meaning |
|---|---|
| 0 | The command did what it was asked. |
| 1 | The command worked and the answer is no: a run that failed, a signal that was not delivered, a replay that differs, a gate that refuses a result, a ledger that was changed. Each command below says when. |
| 2 | A mistake: a run that does not exist, an option that is missing or wrong, a file that cannot be read, a person who may not approve. The message starts with `Error:` and nothing was changed. |

## honeyguide new { #new }

`honeyguide new PATH` makes a project in a new or empty folder: the code, tests that
pass, and a README with the commands to run it. Nothing in it needs a model or an API
key.

```console
$ honeyguide new refunds --template workflow
made refunds from the workflow template:
  .gitignore
  pyproject.toml
  README.md
  refunds/__init__.py
  refunds/__main__.py
  refunds/app.py
  tests/conftest.py
  tests/test_app.py
  tests/test_commands.py

next:
  cd refunds
  uv sync
  uv run python -m refunds
  uv run pytest
```

`--template` chooses what the project starts with:

| Template | What it makes |
|---|---|
| `agent` (the default) | An agent with a plain function as its tool and an answer of a fixed shape. It answers with a scripted model until `AGENT_MODEL` names a real one. |
| `workflow` | A durable workflow of plain function nodes and steps: it routes on the state, waits for a person's signal, and has `build_app` for the commands on this page. |
| `write` | A workflow that proposes a high-risk change to a simulated CRM, which a person approves before the action plane makes it once. |

`--name` sets the name of the project, which is the folder's name otherwise. The
Python package is that name in lower case with `_` for anything else, so `refunds` above
and `my-agent` becomes `my_agent`. A name that would hide a module of the standard
library or one Honeyguide needs is refused, and so is a folder that is not empty. The
project depends on the version of Honeyguide that made it (`honeyguide~=X.Y.Z`).

## honeyguide db { #db }

`honeyguide db migrate` creates or upgrades the tables of every Honeyguide package.
Migrations only go forward and each is applied once, so the command can be run again at
any time, and from several processes at once. On Postgres it also adds the pgvector
column of the memory tables when the extension can be used.

```console
$ honeyguide db migrate
applied 17 migrations:
  core:1:controls
  core:2:model_quality
  runtime:1:runs_and_journal
  runtime:2:ended_runs
  actions:1:ledger_and_approvals
  actions:2:approval_events
  actions:3:retention
  actions:4:ledger_chain
  actions:5:action_writes
  actions:6:same_proposals
  context:1:memory
  context:2:word_index
  routing:1:spend
  evals:1:reviews
  evals:2:live_scores
  server:1:webhooks
  server:2:slack_messages
in place: core 2, runtime 2, actions 6, context 2, routing 1, evals 2, server 2

$ honeyguide db migrate
the database is up to date
in place: core 2, runtime 2, actions 6, context 2, routing 1, evals 2, server 2
```

`--simulated-crm` also creates the tables of the simulated CRM, which is for development
and tests.

## honeyguide run { #run }

`honeyguide run WORKFLOW` starts a run. By default the run is queued for the workers:

```console
$ honeyguide run refund --tenant acme --input '{"order_id": "A-100", "amount": 120}'
run run_01a289f95d05755486444817fef01403: queued
  workflow   refund (version 1)
  tenant     acme, for cli
  created    2026-12-18 16:25:50 UTC, ended -
  used       model calls: 0, tool calls: 0, tokens: 0, cost: $0.0000
```

With `--here` the run is executed in this process, which needs no worker. This is a run
of the reference application:

```console
$ honeyguide run lead-assignment --tenant acme --input '{"lead_id": "L-1001"}' --key lead:L-1001 --here
run run_01a289f9e33271f08e43fb7ee064eb5f: completed
  workflow   lead-assignment (version 1)
  tenant     acme, for cli
  created    2026-12-18 16:26:24 UTC, ended 2026-12-18 16:26:24
  used       model calls: 4, tool calls: 1, tokens: 2176, cost: $0.0062
  result     {"account_owner": "", "assignment": {"owner_id": "ada", "reason": "Ada Okafor covers the lead and has the fewest open leads (7)."}, "candidates": [{"capacity": 20, "id": "ada", "name": "Ada Okafor", "open_leads": 7, "out_of_office": false}, {"capacity": 20, "id": "jonas", "name": "Jonas Weber", "open_leads": 3, "out_of_office": true}], "lead_id": "L-1001", "outcome": "assigned", "owner_id": "ada", "rating": "hot", "region": "emea", "score": 95, "segment": "enterprise"}
```

| Option | Meaning |
|---|---|
| `--tenant` | The tenant the run is made for, `default` when not given. |
| `--input` | The input of the run, as JSON or as `@FILE` for JSON in a file. |
| `--as`, `--role` | The person the run is made for, and a role of that person. `--role` may be given again. Without `--as` the run is made for the command line itself, which shows as `for cli`. |
| `--key` | Start the run once: a second start with this key returns the first run. |
| `--mode` | `live`, `shadow` or `eval`. In [shadow mode](write-back.md#shadow-mode-and-evaluation-runs) writes are recorded and not made. |
| `--version` | The version of the workflow. The default version when not given. |
| `--tag` | A label for the run, as `KEY=VALUE`. May be given again. |
| `--input-trust` | How far the input is trusted: `external`, `user` (the default), `tenant_verified` or `system`. Use `external` for text from outside the tenant, such as a web form. |
| `--here` | Execute the run in this process instead of leaving it to a worker. |
| `--wait`, `--timeout` | Wait until a worker has finished the run or the run waits for something. With `--timeout`, give up after that many seconds, which ends the command with exit code 2 and leaves the run as it is. |
| `--json` | Print the run as JSON: the whole record, with its state, its usage and what it waits for. |

With `--here` or `--wait` the command ends with exit code 1 when the run failed, was
stopped or was escalated.

## honeyguide worker { #worker }

`honeyguide worker` executes runs until it is stopped. It claims runnable runs, executes
them and keeps their leases alive.

```console
$ honeyguide worker
worker started: lead-assignment; up to 8 runs at a time. Stop it with Ctrl-C.
worker stopped after 2 executions
```

Stop a worker with Ctrl-C or SIGTERM. It stops claiming, lets the active runs reach a
checkpoint and hands back what is left, so another worker continues those runs. Any
number of workers can serve one database. When `OTEL_EXPORTER_OTLP_ENDPOINT` is set, the
worker sends the trace of every run that ends to that OpenTelemetry collector; see
[Logs and spans](debugging.md#logs-and-spans).

`--once` executes what is runnable now and ends, which suits a scheduled job and the
sessions on this page:

```console
$ honeyguide worker --once
executed 1 run
```

| Option | Meaning |
|---|---|
| `--concurrency` | Runs executed at a time. 8 by default. |
| `--workflow` | Only take runs of this workflow. May be given again. |
| `--poll-interval` | Seconds between two looks at the queue. 0.05 by default. |
| `--claim-batch` | Most runs taken from the queue at one look, so that runs that become runnable together spread over the workers. 8 by default. |
| `--sweep-interval` | Seconds between two rounds of the action plane's housekeeping: timeouts of approvals, retries of writes, reconciliation. 5 by default. |
| `--no-sweeps` | Leave that housekeeping to another process. |
| `--no-schedules` | Leave starting scheduled runs to another worker. |
| `--once` | Execute what is runnable now and end. |
| `--grace` | Seconds the active runs get to reach a checkpoint when the worker is stopped. 20 by default. |

## honeyguide serve { #serve }

`honeyguide serve` serves the HTTP API: requests start runs, follow their events, decide
approvals, and webhooks tell other systems when a run ends or an approval is asked for.
It needs uvicorn, which `pip install "honeyguide[server]"` installs, and your application.

```console
$ export HONEYGUIDE_API_KEY=...
$ honeyguide serve --tenant acme --worker
serving lead-assignment for tenant acme on http://127.0.0.1:8000, with the approvals page at http://127.0.0.1:8000/inbox. Stop it with Ctrl-C.
```

Every request but `GET /v1/health` and the approvals page must carry a key as a bearer
token: the one in `HONEYGUIDE_API_KEY`, which belongs to the tenant `--tenant` names, or
one in an `api_keys` list on your application, such as a key for each person who decides
on the approvals page. Webhooks come from a `webhooks` list on your application, and from
`HONEYGUIDE_WEBHOOK_URL` with `HONEYGUIDE_WEBHOOK_SECRET`; approval requests go to Slack
when your application has a `slack` attribute. Traces go to an OpenTelemetry collector
when `OTEL_EXPORTER_OTLP_ENDPOINT` is set, as they do from a worker. The `honeyguide.server`
module describes the routes, and builds the same service in your own code.

Stop it with Ctrl-C or SIGTERM. The event streams of clients end, and with `--worker` the
active runs get 20 seconds to reach a checkpoint before what is left is handed back.

| Option | Meaning |
|---|---|
| `--host` | The address to listen on. 127.0.0.1 by default. |
| `--port` | The port. 8000 by default. |
| `--tenant` | The tenant of every request made with the key. `default` by default. |
| `--worker` | Execute runs in the same process, as `honeyguide worker` does. |
| `--concurrency` | With `--worker`, the runs executed at a time. 8 by default. |

## honeyguide mcp-proxy { #mcp-proxy }

`honeyguide mcp-proxy` serves the tools of MCP servers to any MCP client, such as Claude
Desktop, Claude Code or Cursor, with the action plane in front of every write. A read
tool's call is passed through. A write tool's call is decided by policy, waits for a
person's approval when the policy asks for it, and is sent once. It needs the MCP SDK,
which `pip install "honeyguide[mcp]"` installs, and a proxy of yours: an `MCPProxy` in a
module, named with `--proxy`.

```python
# governed.py
from honeyguide.actions.mcp import MCPServer
from honeyguide.server.mcp_proxy import MCPProxy

proxy = MCPProxy([MCPServer("shop", command=["python", "shop_server.py"])], user="dana")
```

Over stdio, the client starts the command itself and talks to it on stdin and stdout, so
it writes nothing else there; what it has to say goes to stderr. Calls act for the proxy's
user. With `--http` it serves streamable HTTP at `/mcp`, and every request needs one of
the proxy's `api_keys`, or the key in `HONEYGUIDE_API_KEY`, as a bearer token.

```console
$ honeyguide mcp-proxy --proxy governed:proxy --db sqlite:///governed.db
MCP proxy honeyguide: serving over stdio for dana
```

Approvals are decided with `honeyguide approvals` on the same database, or on the page of
`honeyguide serve`. A call that is approved while it waits answers with the tool's result;
otherwise it answers that it waits, and the proxy's `honeyguide_action_status` tool tells
the client later how it ended.

A proxy made with `app=` also offers workflows of your application as tools: a call starts
a run and answers with its result, or with its run id for the `honeyguide_run_status`
tool. [Your workflows as tools](mcp.md#your-workflows-as-tools) shows how.

| Option | Meaning |
|---|---|
| `--proxy` | Your proxy as `module:attribute`: an `MCPProxy`, or a function that returns one. Read from `HONEYGUIDE_MCP_PROXY` when not given. |
| `--http` | Serve streamable HTTP instead of stdio. |
| `--host` | With `--http`, the address to listen on. 127.0.0.1 by default. |
| `--port` | With `--http`, the port. 8100 by default. |

## honeyguide runs { #runs }

`honeyguide runs list` lists the runs of a tenant, the newest first.
`honeyguide runs show` says where one run stands.

```console
$ honeyguide runs list --tenant acme
run                                   workflow         status     created (UTC)        updated (UTC)
run_01a289f9e57d777197542d6f8b6ee18c  lead-assignment  waiting    2026-12-18 16:26:25  2026-12-18 16:26:26
run_01a289f9e33271f08e43fb7ee064eb5f  lead-assignment  completed  2026-12-18 16:26:24  2026-12-18 16:26:24

$ honeyguide runs show run_01a289f9e57d777197542d6f8b6ee18c --tenant acme
run run_01a289f9e57d777197542d6f8b6ee18c: waiting
  workflow   lead-assignment (version 1)
  tenant     acme, for cli
  created    2026-12-18 16:26:25 UTC, ended -
  used       model calls: 2, tool calls: 1, tokens: 1028, cost: $0.0002
  waits for  ["approval:act_ae5a186ffe1febbec64caae744541af9"]
```

| Command | Options |
|---|---|
| `honeyguide runs list` | `--tenant` (`default` when not given), `--status` (one of `queued`, `running`, `waiting`, `completed`, `failed`, `stopped`, `escalated`, `cancelled`), `--workflow`, `--limit` (50 by default), `--json` |
| `honeyguide runs show RUN_ID` | `--tenant`: when given, a run of another tenant is reported as not found. `--json` |
| `honeyguide runs cancel RUN_ID` | `--tenant` |
| `honeyguide runs retry RUN_ID` | `--tenant`, `--discard-in-flight` |

`honeyguide runs retry` puts a failed, stopped or escalated run back in the queue, from
its last checkpoint. Calls that were completed are not made again. In the refund
workflow the payment service was down when a worker reached the `pay` node:

```console
$ honeyguide runs show run_01a289f95d05755486444817fef01403
run run_01a289f95d05755486444817fef01403: failed
  workflow   refund (version 1)
  tenant     acme, for cli
  created    2026-12-18 16:25:50 UTC, ended 2026-12-18 16:25:52
  used       model calls: 0, tool calls: 0, tokens: 0, cost: $0.0000
  error      {"details": {}, "message": "the payment service does not answer", "node": "pay", "type": "RuntimeError", "visit": "1.0:pay"}

$ honeyguide runs retry run_01a289f95d05755486444817fef01403
run run_01a289f95d05755486444817fef01403 is queued again

$ honeyguide worker --once
executed 1 run

$ honeyguide runs show run_01a289f95d05755486444817fef01403
run run_01a289f95d05755486444817fef01403: completed
  workflow   refund (version 1)
  tenant     acme, for cli
  created    2026-12-18 16:25:50 UTC, ended 2026-12-18 16:25:54
  used       model calls: 0, tool calls: 0, tokens: 0, cost: $0.0000
  result     {"amount": 120.0, "order_id": "A-100", "receipt": "refunded 120.00 for order A-100", "reviewed_by": "dana"}
```

The review that the run had waited for was not asked for a second time: the retry started
at the node that failed. `--discard-in-flight` forgets the journal entries of the step
that failed and executes that step from scratch. A run in another status cannot be
retried, and the command says so and ends with exit code 1.

`honeyguide runs cancel` cancels a run. A run that is executing stops at its next call.

```console
$ honeyguide runs cancel run_01a289f97204747a8977c9ddc8855ff3
run run_01a289f97204747a8977c9ddc8855ff3 is cancelled

$ honeyguide runs cancel run_01a289f97204747a8977c9ddc8855ff3
run run_01a289f97204747a8977c9ddc8855ff3 had ended already
```

The second command ends with exit code 1.

## honeyguide signal { #signal }

`honeyguide signal RUN_ID NAME` sends a signal to a run. The refund workflow waits for
the signal `reviewed`:

```console
$ honeyguide runs show run_01a289f95d05755486444817fef01403
run run_01a289f95d05755486444817fef01403: waiting
  workflow   refund (version 1)
  tenant     acme, for cli
  created    2026-12-18 16:25:50 UTC, ended -
  used       model calls: 0, tool calls: 0, tokens: 0, cost: $0.0000
  waits for  ["reviewed"]

$ honeyguide signal run_01a289f95d05755486444817fef01403 reviewed --payload '{"by": "dana"}'
signal reviewed delivered to run run_01a289f95d05755486444817fef01403
```

The signal makes the run runnable, and a worker continues it. A signal that is sent
before the run waits for it is kept and delivered when the run gets there.

| Option | Meaning |
|---|---|
| `--payload` | What the signal carries, as JSON or as `@FILE`. |
| `--tenant` | The tenant the run belongs to. |
| `--dedupe-key` | Deliver the signal once: a second one with this key is dropped. |

When the run has ended, or the signal is a duplicate, the command says that the signal
was not delivered and ends with exit code 1.

## honeyguide approvals { #approvals }

A write that policy sends to a person waits as an approval request. The run that
proposed it is paused meanwhile. The [safe actions guide](write-back.md) explains when
that happens. In the reference application it happens for the lead whose text was
flagged as a suspected prompt injection:

```console
$ honeyguide approvals list --tenant acme
approval                              status   action                  risk  change
apr_5f4f026f0892c46ec9936aa9e3f7fd3e  pending  lead.set_qualification  low   update Lead/L-1005 (Rating: None -> 'warm', Region: None -> 'emea', Score: None -> 45, Segment: None -> 'mid_market')

$ honeyguide approvals show apr_5f4f026f0892c46ec9936aa9e3f7fd3e --tenant acme
approval apr_5f4f026f0892c46ec9936aa9e3f7fd3e: pending
  action     lead.set_qualification (low risk), run run_01a289f9e57d777197542d6f8b6ee18c
  change     update Lead/L-1005 (Rating: None -> 'warm', Region: None -> 'emea', Score: None -> 45, Segment: None -> 'mid_market')
  reason     The qualifier's findings.
  asked for  the data behind this proposal was flagged as a suspected prompt injection
  needs      1 of role:approver; asked 2026-12-18 16:26:26 UTC, expires 2026-12-19 16:26:26

$ honeyguide approvals approve apr_5f4f026f0892c46ec9936aa9e3f7fd3e --tenant acme --as dana --comment "checked by hand"
dana approved apr_5f4f026f0892c46ec9936aa9e3f7fd3e: the request is approved
```

For a write that deletes a record, `show` also lists the fields that will be gone. An
approval covers the exact change that was shown and no other. A request that needs more
than one approver stays pending, and the command says how many more are needed.
`honeyguide approvals reject` takes the same options, and the write is not made:

```console
$ honeyguide approvals reject apr_0c13dd3a8b7f055ab75225369945ce22 --tenant acme --as dana --comment "not from a web form"
dana rejected apr_0c13dd3a8b7f055ab75225369945ce22: the request is rejected
```

| Command | Options |
|---|---|
| `honeyguide approvals list` | `--tenant` (`default` when not given), `--status` (`pending` by default, or `approved`, `rejected`, `expired`, `void`, `all`), `--limit` (100 by default), `--json` |
| `honeyguide approvals show APPROVAL_ID` | `--tenant` (`default` when not given), `--json` |
| `honeyguide approvals approve APPROVAL_ID` | `--as` (required), `--tenant` (`default` when not given), `--role`, `--comment` |
| `honeyguide approvals reject APPROVAL_ID` | The same as `approve`. |

`--as` names who decides, and `--role` a role of that person. It may be given again, and
without it the person has the role `approver`. The command line takes the name on trust:
whoever can run it against the database can decide as anybody, so give that access to
the people who may. Somebody the request does not ask is refused, with exit code 2:

```console
$ honeyguide approvals approve apr_0c13dd3a8b7f055ab75225369945ce22 --tenant acme --as eve --role intern
Error: user:eve is not an approver of this request
```

With the application given, a decision takes effect at once: the write is made, or the
run is told. Without it the decision is recorded, and the housekeeping of a worker picks
it up.

## honeyguide kill-switch { #kill-switch }

A kill switch stops writes at once: all of them, or those of one tenant, one connector,
one workflow or one action. An engaged switch makes the action plane refuse the writes
it covers before anything is sent. Runs go on, and their proposals come back as blocked.

```console
$ honeyguide kill-switch engage --tenant acme --reason "the CRM import is running" --by dana
kill switch tenant:acme is engaged: writes of tenant acme are refused

$ honeyguide kill-switch list
switch       state    set (UTC)            by    reason
tenant:acme  engaged  2026-12-18 16:26:32  dana  the CRM import is running
```

An approval does not get a write past an engaged switch. The second write of this run
was approved while the switch was engaged, and it was refused all the same. The run went
on and ended without an owner for the lead:

```console
$ honeyguide runs show run_01a289f9e57d777197542d6f8b6ee18c --tenant acme
run run_01a289f9e57d777197542d6f8b6ee18c: completed
  workflow   lead-assignment (version 1)
  tenant     acme, for cli
  created    2026-12-18 16:26:25 UTC, ended 2026-12-18 16:26:34
  used       model calls: 4, tool calls: 1, tokens: 2199, cost: $0.0064
  result     {"account_owner": "", "assignment": {"owner_id": null, "reason": "The assignment to chiara did not go through: lead.assign_owner: blocked (kill switch tenant:acme is engaged: the CRM import is running)"}, "candidates": [{"capacity": 20, "id": "chiara", "name": "Chiara Russo", "open_leads": 5, "out_of_office": false}], "lead_id": "L-1005", "outcome": "unassigned", "owner_id": "", "rating": "warm", "region": "emea", "score": 45, "segment": "mid_market"}

$ honeyguide kill-switch release --tenant acme --by dana
kill switch tenant:acme is released: writes of tenant acme may go on
```

| Command | Options |
|---|---|
| `honeyguide kill-switch engage` | One of `--tenant`, `--connector`, `--workflow` and `--action`, or none of them for every write. `--reason` is kept for the record and shown in the refusals the switch causes. `--by` records who set it. |
| `honeyguide kill-switch release` | The same as `engage`. |
| `honeyguide kill-switch list` | `--json` |

These commands need the database and not the application, so they work from any machine
that reaches the database. `list` shows every switch that was ever set, with its state.

## honeyguide ledger { #ledger }

`honeyguide ledger verify` checks that the record of writes and approvals was not changed
afterwards. It needs the hash chain, which is off until you turn it on: every process that
writes actions (workers, `honeyguide serve`, `honeyguide prune`) links each stage entry
into its tenant's chain when it has `HONEYGUIDE_LEDGER_KEY`, a secret of at least 16
bytes, or `HONEYGUIDE_LEDGER_CHAIN=on` for a chain without a key. Give them all the same
key: a process with another key cannot add to the chain, and its writes fail.

```console
$ export HONEYGUIDE_LEDGER_KEY=...
$ honeyguide ledger verify
acme: 11 links, 10 stage entries checked, 0 pruned (key d044511df69f0eba)
ok: the chain was not changed
```

Here someone with access to the database changed who approved a write, from dana to
mallory, and the command ends with exit code 1:

```console
$ honeyguide ledger verify
acme: 11 links, 10 stage entries checked, 0 pruned (key d044511df69f0eba)
  stage entry 6 of action act_5260a54fdcd8d8d06b26e5992a569c91 was changed after it was written
problems in 1 of 1 chains
```

It also finds a stage entry removed other than by `honeyguide prune`, one added by hand or
by a process without the chain, and a link that was changed or removed. A chain made with
a key is checked with the same key, and only someone who has the key could rebuild it to
hide an edit. A chain without a key can be rebuilt by anyone who can write to the
database, and a chain cut short, with its head moved back, looks whole either way. Both
show against heads kept outside the database. `honeyguide ledger head` prints where each
chain ends:

```console
$ honeyguide ledger head
tenant  links  hash                                                              last link (UTC)
acme    11     46eef39a735e9a00c013158284c7a3e871807625329b373e9bf9b2a2ccbad492  2026-12-20 04:57:10
```

Keep its `--json` output on a schedule somewhere the database's administrators cannot
change, such as a log service or write-once storage, appending to one file each time.
`honeyguide ledger verify --heads FILE` then checks that every head in the file is still in
its chain.

| Command | Options |
|---|---|
| `honeyguide ledger verify` | `--tenant` checks only that tenant's chain. `--heads` names a file of heads kept earlier. `--json` prints the reports, with every problem, as JSON. |
| `honeyguide ledger head` | `--tenant`, `--json` |

The chain covers the stage log, where every proposal, decision, approval, write and
check is recorded, from the moment it was turned on; `verify` counts what came before.
Each action's row in `hg_actions`, which says where it stands now, is not covered.

## honeyguide trace { #trace }

A trace is the whole record of a run in one JSON file: every call with its input and
its result, in order. `honeyguide trace export` writes it. The other trace commands read
such files and need no database.

```console
$ honeyguide trace export run_01a289f9e33271f08e43fb7ee064eb5f --tenant acme -o L-1001.json
wrote L-1001.json: 12 calls of run run_01a289f9e33271f08e43fb7ee064eb5f

$ honeyguide trace show L-1001.json
run run_01a289f9e33271f08e43fb7ee064eb5f: lead-assignment 1, completed
12 calls, 4 model calls, 1 tool call, 2,176 tokens, $0.0062, 31 ms

 #  node       call                           status     time
 1  qualifier  retrieve memory                completed  1 ms
 2  qualifier  model lead_qualification       completed  1 ms  small · 459 tokens · $0.0001 · asks for company_profile
 3  qualifier  tool company_profile           completed  0 ms
 4  qualifier  model lead_qualification       completed  1 ms  small · 516 tokens · $0.0001 · asks for handoff_to_shortlist
 5  shortlist  action lead.set_qualification  completed  4 ms  succeeded
 6  shortlist  lookup crm:Lead                completed  0 ms
 7  shortlist  query crm:User                 completed  0 ms
 8  assigner   retrieve memory                completed  2 ms
 9  assigner   model lead_assignment          completed  1 ms  large · 577 tokens · $0.0031 · asks for propose_lead__assign_owner
10  assigner   action lead.assign_owner       completed  5 ms  succeeded
11  assigner   model lead_assignment          completed  1 ms  large · 624 tokens · $0.0029
12  wrap_up    lookup crm:Lead                completed  0 ms
```

`honeyguide trace diff` says where two runs first differ. The runs are compared call by
call, in an order that does not depend on timing: by node, kind and name, then by input,
then by how the call ended, then by its result. Like `diff`, the command ends with exit
code 0 when the runs are the same and with 1 when they differ.

```console
$ honeyguide trace diff L-1001.json L-1005.json
The runs differ from call 1 (qualifier / memory): different input.
```

`honeyguide trace view` writes one run as a page, and `honeyguide trace diff -o` writes
the comparison of two as a page. A page stands alone: it loads nothing and runs no
script. The [evaluation guide](evals.md#pages-to-look-at) shows both.

```console
$ honeyguide trace view L-1001.json -o L-1001.html
wrote L-1001.html

$ honeyguide trace diff L-1001.json L-1005.json -o diff.html --left-name L-1001 --right-name L-1005
The runs differ from call 1 (qualifier / memory): different input.
wrote diff.html
```

| Command | Options |
|---|---|
| `honeyguide trace export RUN_ID` | `-o`, `--out` (required): the JSON file to write. `--tenant`: when given, a run of another tenant is refused. `--redact`, `--pii` |
| `honeyguide trace show TRACE` | None. |
| `honeyguide trace view TRACE` | `-o`, `--out` (required): the HTML file to write. `--title`, `--redact`, `--pii` |
| `honeyguide trace diff LEFT RIGHT` | `-o`, `--out`: also write the comparison as an HTML page. `--left-name`, `--right-name`, `--title`, `--redact`, `--pii` |
| `honeyguide trace redact TRACE` | `-o`, `--out` (required): the trace file to write. `--pii` |

A trace holds what the run read and wrote, including what people typed and what models
answered. `--redact` masks passwords, keys and tokens: values under keys such as
`password`, `token` and `api_key`, and text that looks like a credential. `--pii` also
masks e-mail addresses, phone numbers and US social security numbers.
`honeyguide trace redact` writes a masked copy of a trace file.

```console
$ honeyguide trace redact L-1001.json -o L-1001.safe.json --pii
wrote L-1001.safe.json
```

Masking finds what follows a known pattern and nothing else. Read a trace before it goes
into a repository or leaves your hands.

## honeyguide replay { #replay }

`honeyguide replay` runs a recorded run again on today's code and says where it differs.
The source is the id of a run in the database, or a trace file such as one kept in the
repository as a regression test. With a file and no database, the replay runs in a
database in memory.

```console
$ honeyguide replay L-1001.json
replayed run run_01a289f9e33271f08e43fb7ee064eb5f as run_01a289fa18e37cac92e882613bad8d6c: completed
  12 calls answered from the recording, 0 made live
  same path and same results as the recording
```

In the `recorded` mode, which is the default, every call is answered from the recording.
Nothing reaches a model, a tool or a system of record. What is checked is your code: it
has to make the same calls with the same inputs. A call that the recording does not hold
ends the replayed run as failed, and the command says where the two runs part:

```console
$ honeyguide replay L-1001.changed.json
replayed run run_01a289f9e33271f08e43fb7ee064eb5f as run_01a289fdf6b879bb8c0bb3f72c2ac27d: failed
  3 calls answered from the recording, 0 made live
  The runs differ from call 4 (qualifier / lead_qualification): only in the recording.
```

In the `evidence` mode the tools, look-ups and retrievals are answered from the
recording, and the models are asked again. The writes are proposed again as well: a
write to a simulated connector is made, and a write to any other connector is recorded
and not made. So this mode belongs on a test database that holds the records as they
were before the recorded run. Here it ran on the database that already held the result
of the first run, and the first write came out differently:

```console
$ honeyguide replay L-1001.json --mode evidence
replayed run run_01a289f9e33271f08e43fb7ee064eb5f as run_01a289fa1af67a23ab77d6f4ce5de78a: completed
  6 calls answered from the recording, 6 made live
  The runs differ from call 5 (shortlist / lead.set_qualification): different result.
```

| Option | Meaning |
|---|---|
| `--mode` | `recorded` or `evidence`, as above. |
| `--version` | Replay on this version of the workflow instead of the recorded one. |
| `-o`, `--out` | Write the comparison of the two runs as an HTML page. |
| `--save` | Write the trace of the replayed run to a JSON file. |
| `--tenant` | The tenant the run belongs to, for a run that is named by its id. |

The command ends with exit code 0 when the replay took the same path with the same
results, and with 1 when it differs. That makes a trace in the repository a regression
test for one line of a CI job. The [workflows guide](workflows.md#replay) has the same
in Python, and the [evaluation guide](evals.md#recorded-runs-as-cases) turns recorded
runs into eval cases.

## honeyguide eval { #eval }

The eval commands run suites of cases, decide whether a result may go on, and show
results. The [evaluation guide](evals.md) walks through them with their output. They
take a suite or a saved result and do not use `--app`: a suite names its own target.

| Command | What it does |
|---|---|
| `honeyguide eval run SUITE` | Runs the cases of a suite and reports the pass rates. |
| `honeyguide eval cases SUITE` | Lists the cases of a suite with their checks. Reading the file also checks it. |
| `honeyguide eval gate RESULT` | Decides whether a saved result may go on. |
| `honeyguide eval promote RESULT` | Makes a saved result the baseline that later runs are compared with. |
| `honeyguide eval report RESULT` | Writes a saved result as a page to look at. |
| `honeyguide eval add-trace SUITE TRACE` | Adds a recorded run to a suite file as a new case. |
| `honeyguide eval reviews list`, `show`, `decide` | Answers the questions that checks put to a person. |
| `honeyguide eval apply-reviews RESULT` | Brings the decisions made since into a saved result. |
| `honeyguide eval live` | Shows how the runs that [live evals](evals.md#evals-on-live-traffic) scored in production did. |
| `honeyguide eval record RESULT` | Tells the model router how the models did in a saved result. |
| `honeyguide eval quality TASK_TYPE` | Shows what the model router knows about the models on a task type. |

`SUITE` is a `.yaml`, `.yml` or `.json` file, or `MODULE:ATTRIBUTE` for a suite written
in Python. `RESULT` is the JSON file that `eval run -o` wrote.

### eval run

| Option | Meaning |
|---|---|
| `-t`, `--target` | What to run, as `MODULE:ATTRIBUTE`. The suite's own target by default. |
| `-n`, `--runs` | How often each case is attempted. |
| `--case`, `--tag` | Run only this case, or only the cases with this tag. Both may be given again. |
| `--concurrency` | How many attempts run at the same time. 4 by default. |
| `--clock` | `system` or `simulated`. With `simulated` every attempt runs on a clock of its own that only moves when the run waits. |
| `--judge` | The model gateway that LLM judges ask, as `MODULE:ATTRIBUTE`. |
| `-o`, `--out` | Write the result to this JSON file. |
| `--report` | Write the report to this HTML file. |
| `--traces`, `--save-traces` | A folder for traces, and which attempts leave one there: `failed` (the default), `all` or `none`. |
| `--meta` | Keep a note with the result, as `KEY=VALUE`, such as a commit. |
| `--baseline` | Compare the result with this baseline. |
| `--gate` | End with exit code 1 when the gate refuses the result. |
| `-q`, `--quiet` | Do not show progress. |

The database is only needed for checks that ask a person: their questions go on the
review queue in it. The command ends with exit code 0 when the suite ran, whatever its
pass rates. With `--gate` it ends with 1 when the gate refuses the result. A mistake in
the suite or in an option ends it with 2.

### The gate's options

`eval run`, `eval gate` and `eval report` take the same options for the gate. The
[evaluation guide](evals.md#baselines-and-the-gate) explains what the gate decides.

| Option | Meaning |
|---|---|
| `--alpha` | The significance level for a regression against the baseline. 0.05 by default. |
| `--min-drop` | How far a pass rate has to fall before the fall can count, as a share: 0.1 is ten points. 0 by default. |
| `--correction` | How the number of cases is accounted for when each is tested: `holm` (the default) or `none`. |
| `--min-pass-rate` | The share of attempts the suite as a whole must pass, such as 0.9. |
| `--min-case-pass-rate` | The share of its attempts every single case must pass. |
| `--max-cost-increase` | Refuse a result whose cost per attempt rose by more than this share of the baseline's. |
| `--allow-hard-failures` | Do not refuse a result for a failed hard check. |
| `--allow-errors` | Do not refuse a result for attempts that could not run. |
| `--allow-missing` | Do not refuse a result that lacks a case of the baseline. |

### The other eval commands

| Command | Options |
|---|---|
| `honeyguide eval cases SUITE` | `--tag`: list only the cases with this tag. |
| `honeyguide eval gate RESULT` | `--baseline`, `--report`, and the gate's options. Without `--baseline` only the absolute rules apply: hard checks, attempts that could not run and the minimum pass rates. Ends with exit code 0 when the gate passes and with 1 when it refuses the result. |
| `honeyguide eval promote RESULT` | `-o`, `--out` (required): the baseline file to write. A result with attempts that could not be run is refused. |
| `honeyguide eval report RESULT` | `-o`, `--out` (required): the HTML file to write. `--baseline`, `--gate` to show the gate's decision on the page, `--title`, and the gate's options. Ends with exit code 0 whatever the result says. |
| `honeyguide eval add-trace SUITE TRACE` | `--id` (the run's id by default), `--description`, `--replay` (`recorded` by default, `evidence` or `live`), `--tag`. The suite file is created when it does not exist, and the trace is copied to the `traces` folder next to it. |
| `honeyguide eval reviews list` | `--suite`, `--decided` to list the decided reviews and not the open ones, `--limit` (100 by default) |
| `honeyguide eval reviews show REVIEW` | None. |
| `honeyguide eval reviews decide REVIEW` | `--pass` or `--fail`, `--by` (required), `--reason`, `--value` for a grade between 0 and 1. A review can be decided once. |
| `honeyguide eval apply-reviews RESULT` | `-o`, `--out`: where to write the updated result. `RESULT` itself by default. |
| `honeyguide eval record RESULT` | `--tenant` to record for that tenant only, `--task-type` to record only that task type. Record a result once: the counts add up. |
| `honeyguide eval quality TASK_TYPE` | `--tenant` to add that tenant's own measurements to the shared ones. |

The `reviews`, `apply-reviews`, `record`, `quality` and `live` commands work on the database.

### eval live

`honeyguide eval live` shows how the runs that [live evals](evals.md#evals-on-live-traffic)
scored did: for each live evals and workflow version, how many runs passed, the pass rate
with its 95% confidence interval, each check, and the latest runs that failed.

```console
$ honeyguide eval live --failures 2
support-quality: workflow support, version 3
  30 runs scored: 28 passed, 2 failed
  pass rate 93.3% (95% interval 78.7% to 98.2%)
  check          passed  rate
  status         30/30   100.0%
  output.answer  28/30   93.3%
  latest failures: run_01a29211e3ea7330834d9dc3ea2bf6a0, run_01a29211e3d57efdad75fe635430eb46
  runs that ended from 2026-12-17 06:39:35 to 2026-12-17 21:09:35 UTC

support-quality: workflow support, version 4
  30 runs scored: 25 passed, 5 failed
  pass rate 83.3% (95% interval 66.4% to 92.7%)
  check          passed  rate
  status         30/30   100.0%
  output.answer  25/30   83.3%
  latest failures: run_01a29211e42871b4985b03a1207e1fd5, run_01a29211e4227c819a017429bc76d56e
  runs that ended from 2026-12-17 21:39:35 to 2026-12-18 12:09:35 UTC
```

| Option | Meaning |
|---|---|
| `--name` | Only the scores of the live evals of this name. |
| `--workflow` | Only runs of this workflow. |
| `--tenant` | Only runs of this tenant. |
| `--since` | Count the runs that ended in this last stretch of time: a number and a unit, `s`, `m`, `h`, `d` or `w`. `7d` by default. |
| `--failures` | How many of the runs that failed to list for each workflow version. 5 by default. |
| `--json` | Print the summary as JSON. |

## honeyguide prune { #prune }

`honeyguide prune` deletes what ended long enough ago, so data is kept only as long as it
is needed. It deletes runs that ended before the time `--older-than` gives, each with its
whole journal and its signals, and the records of webhook and Slack deliveries made before
then. Without `--yes` it shows what it would delete and asks first.

```console
$ honeyguide prune --older-than 180d --actions-older-than 730d
would delete:
  runs        1 that ended before 2026-06-23 01:51:30 UTC, with 63 journal entries and 0 signals; 1 kept for the legal_hold tag
  actions     2 that finished before 2024-12-20 01:51:30 UTC, with 18 stage entries and 0 approval requests; 2 kept for the legal_hold tag of their run
Delete them? [y/N]:
```

A run that has not ended is never deleted, however old. Nor is a run tagged `legal_hold`
(`honeyguide run --tag legal_hold=case-7`), or the writes it made. The action plane's
ledger, the record of what was written to other systems and who allowed it, is pruned only
when `--actions-older-than` asks, usually after a longer time, and an action that ended
needing a person stays until someone records what they found. With the
[ledger's hash chain](#ledger) on, a prune adds a link that names the actions it removed,
so it needs the same `HONEYGUIDE_LEDGER_KEY` as the processes that write. From Python,
`runtime.prune(...)` and `plane.prune(...)` do the same.

| Option | Meaning |
|---|---|
| `--older-than` | Delete runs that ended longer ago than this: a number and a unit, `s`, `m`, `h`, `d` or `w`, such as `180d`. Required. |
| `--actions-older-than` | Also delete the actions that finished longer ago than this, with their stage logs and approval requests. |
| `--tenant` | Only this tenant's runs and actions. Delivery records are then kept. |
| `--workflow` | Only runs of this workflow. Delivery records are then kept. |
| `--keep-tag` | Keep runs that carry this tag, and their actions. `legal_hold` by default; an empty value keeps none. |
| `--dry-run` | Count what would be deleted, and delete nothing. |
| `--yes` | Delete without asking first, as a scheduled job must. |

## What the command line does not do

- It has no development server and no watch mode. `honeyguide run --here` is the short
  loop: one run, in one process, on a SQLite file.
- It does not manage memory. Stored memory is read, reviewed and erased from Python, as
  the [memory guide](memory.md) shows.
