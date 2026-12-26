# Database

One database holds everything Honeyguide keeps: the queue of runs and their journal, the
action ledger and approvals, memory, model spending, kill switches and eval reviews.
Because they share a database, a run's checkpoint and the ledger entry of its write
commit in the same transaction.

## Postgres and SQLite

SQLite is built in and needs no server. A SQLite file keeps runs durable on one machine:
a run survives its process being killed, which the crash tests check on SQLite, and
several processes on the machine can share the file, one writing at a time. The file is
kept in WAL mode with `synchronous=NORMAL`, so a power failure or a crash of the
operating system can lose the last few commits, though it cannot corrupt the file.

Postgres is the database for a service with many workers, several machines or many
tenants: writers do not wait for each other, row-level security protects memory a second
time, and pgvector gives vector search. The tests run on Postgres 16, which is also what
`docker-compose.yml` starts.

## Connecting

| URL | Database |
|---|---|
| none | `HONEYGUIDE_DATABASE_URL` when it is set, and otherwise `sqlite:///honeyguide.db`. |
| `postgresql://user:password@host:5432/name` | Postgres. `postgres://` works too. |
| `sqlite:///honeyguide.db` | A SQLite file, relative to the current folder. `sqlite:////var/lib/hg.db` for an absolute path. |
| `sqlite://` | SQLite in memory, for tests. |

`Runtime.open()` and the command line read the URL from `HONEYGUIDE_DATABASE_URL` when
they are given none. The command line reads the Postgres schema from
`HONEYGUIDE_DATABASE_SCHEMA`. A schema that does not exist is created, and the
connection's search path is that schema, then `public`.

Postgres needs the `postgres` extra, which installs the asyncpg driver:
`pip install "honeyguide[postgres]"`
([Installation](../getting-started/installation.md#extras)).

**Connections.** Each process opens a pool of one to ten connections, with a timeout of
60 seconds per statement. A statement that runs alone is sent without `BEGIN` and
`COMMIT`, and a connection goes back to the pool without a reset of its session, which
saves up to three round trips per write. Honeyguide leaves the settings of a session alone
once the connection is made, so its own statements need no reset. If your code runs `SET`,
`LISTEN` or session-level advisory locks on the same database object, pass
`reset_connections=True` to `connect`. To change the pool, open the database yourself and
hand it to the runtime:

```python
from honeyguide.core.db import connect
from honeyguide.runtime import Runtime

db = connect("postgresql://honeyguide_app:secret@db/honeyguide", max_size=20)
await db.open()
runtime = Runtime(db)
```

*Recommendation:* keep the sum of the pool sizes of all workers and application processes
below Postgres's `max_connections`, with room for administration.

A connection that sits in a transaction for five minutes without a statement is ended by
Postgres. A worker whose machine or network goes away can leave one behind, and the rows it
has locked would keep its runs from other workers until Postgres notices, which takes two
hours with the usual TCP settings of Linux. If your code holds a transaction open for longer,
pass `idle_transaction_timeout=` in seconds to `connect`, or `None` for no limit.

In `pg_stat_activity` the connections are named `honeyguide`. An `application_name` in the
URL replaces that name.

## A role for Honeyguide { #a-role-for-honeyguide }

Memory is protected twice: by the queries of the framework, which always filter by
tenant, and by row-level security policies in Postgres. Postgres does not apply those
policies to a superuser or to a role with `BYPASSRLS`. So Honeyguide should connect as a
role that is neither.

Run this once as a superuser, in the database Honeyguide uses. It is what
`scripts/postgres-init.sql` does for the compose set-up:

```sql
CREATE EXTENSION IF NOT EXISTS vector;  -- only if memory should use vector search

CREATE ROLE honeyguide_app LOGIN PASSWORD '...' NOSUPERUSER NOBYPASSRLS;
GRANT ALL ON DATABASE honeyguide TO honeyguide_app;
GRANT ALL ON SCHEMA public TO honeyguide_app;
```

Then run the migrations connected as `honeyguide_app`. The role owns the tables it
creates, and the memory tables force row-level security, so the policies apply to their
owner as well. Workers and application processes connect as the same role.

Row-level security covers the memory tables. The other tables are protected by the
framework's queries, which filter by the scope they are given.

## Migrations

```bash
honeyguide db migrate
```

`honeyguide db migrate` creates or upgrades the tables of every Honeyguide package.
Migrations only go forward, each one is applied once, and the command can run from
several processes at once, so it is safe to run on every deploy or every time a worker
starts. `--simulated-crm` adds the tables of the simulated CRM, which are for development
and tests only.

In code, each part migrates its own tables: `runtime.migrate()` those of the core and the
runtime, plus the sets passed as `Runtime(..., migrations=[ROUTING_MIGRATIONS])`;
`plane.migrate()` the action ledger; `memory.migrate()` memory and the vector column.
`Runtime.open()` calls `runtime.migrate()` itself for a SQLite database, and for Postgres
only when it is given `migrate=True`. A query on a database whose tables were never
created fails with an error that names the missing table and this command.

*Recommendation:* when you upgrade Honeyguide, run the migrations before you start
workers with the new version.

## Vector search

Memory ranks keywords with Postgres's full-text search. For vectors it uses pgvector when
the extension is installed, and otherwise computes the similarity in Python, which is
fine for small amounts of memory.

Each migration run checks for the extension and adds the vector column when it can. It
tries to create the extension itself, which a role that is not a superuser usually may
not do; that is why the SQL above creates it first. Installing pgvector later and running
the migrations again is enough.

An approximate index (HNSW) needs pgvector 0.8 or later; see
[Keyword and vector search](../guides/memory.md#keyword-and-vector-search).

## The tables

Every table starts with `hg_`. The [system overview](../architecture/index.md#the-components)
lists them by package.

## Growth

- **The journal** grows with every call a run makes and is append-only: a database trigger refuses
  changes to its rows. This release has no job that removes the journal of old runs, so plan its
  disk space.
- **Memory** has a time to live per layer. `purge_expired` deletes expired items; call
  it from a scheduled job, once per tenant.
- **The action ledger** is kept up to date by the workers' housekeeping: approvals that
  time out, writes to retry, outcomes to reconcile.

## Backups

*Recommendation:* back up the database with Postgres's own tools, with point-in-time
recovery where you can. The journal, the ledger and the approvals are in the one
database, so a restore brings them back together, consistent with each other.

A restore takes every run back to the moment of the backup. Writes to systems of record
made after that moment are no longer in the ledger. Check those systems before you let
workers continue.
