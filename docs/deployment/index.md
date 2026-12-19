# Deploying Honeyguide

Honeyguide is a library, so deploying it means deploying your own application with it.
There is no Honeyguide server to install. Postgres is the only service it needs.

<figure class="hg-diagram">
--8<-- "docs/assets/diagrams/deployment.svg"
<figcaption>Your application and your workers share one Postgres database. Workers call
the model providers directly, or through one gateway service, and write to systems of
record through the action plane.</figcaption>
</figure>

| Part | What it is | How many |
|---|---|---|
| Your application | The processes that start runs, send signals, and show people their approval inbox. They import Honeyguide and open the same database. | As many as your traffic needs. |
| Workers | Processes that execute runs: `honeyguide worker`, or `runtime.worker()` in a process of your own. | Two or more, so that another worker takes over when one dies. |
| Postgres | Holds the journal, the queue, the action ledger, approvals, memory and model spending. | One database, with its usual replicas and backups. |
| A gateway service | Optional. One service that makes the model calls for every worker, so that rate limits, caches and keys are shared. | One. Its cool-downs and caches are kept per process. |

Statements on these pages about what Honeyguide does are covered by its tests. Advice
such as how many workers to run is marked as a recommendation: Honeyguide has been
load-tested on one machine only, as [Load tests](load-tests.md) describes, and has not
run in production yet, as the [status page](../status.md#known-limits) says.

## A first production set-up

1. **A database.** Postgres, with the pgvector extension if memory should use vector
   search. Create a role for Honeyguide that is not a superuser, and let it own the
   tables. [Database](database.md) has the SQL.
2. **The tables.** Run `honeyguide db migrate` as that role, before workers with new
   code start. It can run again at any time.
3. **Workers.** Run `honeyguide worker` with your application, on two or more hosts.
   [Workers and scaling](workers.md) covers shutdown, crashes and new versions.
4. **Keys.** Put provider keys and connector credentials in environment variables or a
   secret store, never in a configuration file. [Configuration](configuration.md) lists
   what is read from where.
5. **Who runs act for.** Your application authenticates people and builds the scope of
   each run from that. The [security model](../architecture/security.md) lists what
   else is yours to provide.
6. **Watching it.** Failed and escalated runs, approvals that wait, kill switches and
   spending. [Monitoring and troubleshooting](operations.md) shows how to see each.

## Try it with Docker Compose

The repository's `docker-compose.yml` starts Postgres 16 with pgvector, and with the
`worker` profile a worker for the [reference application](../examples/lead-assignment.md):

```bash
docker compose --profile worker up --build
```

The worker creates the tables, including those of the simulated CRM, and then waits for
runs. Start one from another shell with the commands on the
[commands page](../guides/commands.md#run).

The compose file is for development. It connects as the database's superuser, which is
exempt from row-level security. Its init script also creates the role `honeyguide_app`,
which is not; [Database](database.md#a-role-for-honeyguide) explains the difference.
