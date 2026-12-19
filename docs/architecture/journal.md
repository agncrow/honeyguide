# Execution journal

Every run has one journal: an ordered, append-only list of events in the table
`hg_journal`, next to the run's row in `hg_runs`. Recovery after a crash, the audit
trail, debugging, replay and evaluation all read this one record. This page says what an
entry holds, how a run's state is kept, how the record is stored, and how it is read
back.

## See a real one

These pages are what `honeyguide trace view` and `honeyguide eval report` write for real
recordings. They stand alone, load nothing and run no script:

| Page | What it shows |
|---|---|
| [A run of the reference application](../reports/lead-assignment-run.html) | Twelve calls in four node visits: memory retrievals, model calls with their tokens and cost, a tool call, look-ups, and two writes with their policy decisions. The lead's web form carries planted instructions, so policy asked a person before each write, and each write shows its approval and its stages. [Its trace file](https://github.com/agncrow/honeyguide/blob/main/examples/lead-assignment/evals/traces/L-1005.json). |
| [A run that survived a killed worker](../reports/crash-recovery-run.html) | The run from [Crash recovery](../tutorials/crash-recovery.md). The first worker was killed while the step `reserve_stock` was in flight; open *Journal* at the bottom to see attempt 1 stop and attempt 2 make the call again. [Its trace file](../reports/crash-recovery.json). |
| [The reference application's eval suite](../reports/lead-assignment-eval.html) | Six cases, three attempts each: pass rates with their intervals, the gate's decision and the comparison with the baseline. [Its result file](../reports/lead-assignment-result.json). |

`scripts/reports.py` writes them again, and a test checks that the published pages are
what the viewer writes today. [Debugging and tracing](../guides/debugging.md) walks
through the same pages.

## What an entry holds

| Column | What it holds |
|---|---|
| `run_id`, `seq` | The run, and the entry's place in it: 1, 2, 3, with no gaps. Together they are the key. |
| `ts` | When the event happened, in seconds since 1970, by the clock of the worker that wrote it. The events that announce a start are written with the run's next write, up to about 50 ms later ([Execution lifecycle](lifecycle.md#claim)). |
| `type` | What happened: `run.started`, `call.completed` and the other [events of a run](lifecycle.md#the-events-of-a-run). |
| `visit` | The node visit the entry belongs to, such as `2.0:assigner`, the node `assigner` in cycle 2, or empty for an event of the whole run. |
| `payload` | The details as JSON: a call's kind, name, input and result, a node's update, a checkpoint's number. |

A call is the unit that matters most. Every effect of a node goes through its context,
and the runtime writes two entries for it:

- `call.started`, with the call's number within the visit, its kind (step, model, tool,
  action, look-up, query, retrieval, memory write, timer, signal, clock or subgraph),
  its name, its input, a hash of the input, and the attempt;
- `call.completed` with the result, or `call.failed` with the error. `call.retry`
  records a retry in between.

## State

The state of a run is not rewritten after every call. A run advances in cycles, and at
the end of each cycle the runtime commits a *checkpoint* into the run's row, in the same
transaction as the event `superstep.committed`:

| Part of the checkpoint | What it is |
|---|---|
| `seq` | The journal entry of the commit. Every later entry belongs to the cycle in flight. |
| `superstep` | The number of the cycle. |
| `state` | The state of the run after the cycle, as the reducers merged it. |
| `tasks` and `joins` | The node visits that are due next, and how far each join has got: which of the branches it waits for have arrived. |
| `taint` | Where each field of the state came from, and how far it can be trusted. |
| `usage` | What the run has spent: turns, tokens, cost, calls and time. |

The run's row also holds its status, its lease, the counter from which the next `seq` is
taken, and *pins*: values the run keeps for the rest of its life, such as the model that
answered its first call of a task type (`pin.set`).

## Persistence

The journal lives in your database, in the same tables on SQLite and on Postgres, and
the same SQL text runs on both. Timestamps are numbers and payloads are JSON (`jsonb` on
Postgres), so nothing depends on one dialect.

- **Only the owner writes.** Every append takes its `seq` from the run's row in the same
  statement or transaction that checks the lease holder and its token. A worker that lost
  its lease cannot add an entry, so entries of two workers never interleave.
- **Writes of many runs share a commit.** On Postgres, the writes that the runs of one
  worker make at the same moment go to the database together, one statement each in one
  transaction, so a busy worker makes one round trip and one commit for many of them.
  Each statement still checks its own run's lease: a write whose lease is gone is refused
  alone, and so is a value the database refuses. A write returns only once the commit it
  shares has been made.
- **Nothing is rewritten.** A database trigger refuses an update of a journal row, on
  Postgres and on SQLite. On Postgres it refuses a delete too, unless the session opts in
  with `honeyguide.allow_journal_delete`, which nothing in this release does.
- **Nothing is removed.** This release keeps every journal row, also of runs that ended
  long ago, so the table grows with the number of runs. Plan for that growth.

Other records sit beside the journal and are tied to it, not copied into it: the action
ledger (`hg_actions` and `hg_action_events`) holds every stage of a write, and the runs
that proposed a write also get those stages as `action.stage` entries; the spend ledger
of the router (`hg_routing_spend`) holds what each tenant spent; memory keeps its own
tables. [System overview](index.md#the-components) lists every table.

## Resume

When a worker claims a run, it loads the checkpoint and the entries written after it.
Then it executes the visits that were due, from their beginning, and every call is looked
up before anything is executed:

| What the journal has for the call | What happens |
|---|---|
| `call.completed` | The recorded result is returned. Nothing is executed or paid for. |
| `call.failed` | The recorded error is raised again. |
| `call.started` and no end | The call was in flight when the last attempt ended, so it is made again, unless it is marked `idempotent=False`: then the run ends as `escalated`. |
| Nothing | The call is executed, and journaled. |

A call is looked up by its visit and its number, and the entry must name the same kind,
name and input hash. When it does not, the code asks for something else than what was
recorded, and the runtime raises `NonDeterminismError` with both calls instead of taking
a new path. That is why time, randomness and I/O go through the context, and why
[versions](../guides/workflows.md#versions) keep a run on the code it started with.

## Replay

A replay executes the same graph again, but answers calls from a recorded trace instead
of from the run's own journal:

| Replay | Calls answered from the recording | Use |
|---|---|---|
| Recorded | All. Nothing reaches a model or another system. | A regression test for workflow code: the replay reports the first call where today's code takes another path. |
| Partial | The first calls; the rest run live. | Running only the end of a long run again. |
| Fork | All but one, whose result you replace. | "What would have happened if the model had answered differently here?" |
| By kind | Some kinds, such as tools and look-ups, while models are asked again. | A recorded case against another model or prompt, on the same evidence. |

`honeyguide replay` runs one from the command line, and
[Evaluation](../guides/evals.md) turns recorded runs into cases of a suite.

## Reading it

| You want | Use |
|---|---|
| Where a run stands | `honeyguide runs show`, or `runtime.get(run_id)` |
| Every call of a run | `runtime.trace(run_id)`, which returns a `Trace`; `honeyguide trace export` writes it to a JSON file |
| A page to look at | `honeyguide trace view TRACE -o page.html` |
| Where two runs differ | `honeyguide trace diff LEFT RIGHT`, or `Trace.first_divergence` |
| The run in another tool | `Trace.to_otlp()`, an OpenTelemetry export for Jaeger, Langfuse, Phoenix or any other OpenTelemetry backend |
| Secrets masked first | `--redact` on the trace commands, and `--pii` for e-mail addresses and phone numbers |

A trace holds what models and tools answered and what people typed. Treat a trace file
like the data of the run itself, and mask it before it leaves your hands.
