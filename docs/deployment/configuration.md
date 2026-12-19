# Configuration

Most of Honeyguide is configured in code, where your application builds the runtime, the
action plane, memory and the model gateway. The command line and the credential sources
read a few environment variables.

## Environment variables

| Variable | Read by | Holds |
|---|---|---|
| `HONEYGUIDE_DATABASE_URL` | the command line, and `Runtime.open()` when it is given no URL | The database URL. Prefer it to `--db`, which other users of the host can read in the process list. When it is not set either, both use the SQLite file `honeyguide.db` in the current folder. |
| `HONEYGUIDE_DATABASE_SCHEMA` | the command line | The Postgres schema of the tables. |
| `HONEYGUIDE_APP` | the command line | Your application, as `module:function`. |
| `HONEYGUIDE_CRED_<NAME>` | `EnvCredentials` | A connector credential for every tenant. |
| `HONEYGUIDE_CRED_<TENANT>__<NAME>` | `EnvCredentials` | A connector credential for one tenant. It wins over the one for every tenant. |
| any name you choose | a router configuration file | A provider key, named in the provider's `api_key_env`. |
| `ANTHROPIC_API_KEY` | the Anthropic SDK | The key for Claude when `AnthropicProvider` is given none. The SDK also finds a signed-in profile. |

In the `HONEYGUIDE_CRED_` names, letters are upper-cased and anything that is not a
letter or a digit becomes `_`. A connector fetches its credential at the moment of a
call, so an agent never holds one. `StaticCredentials` and `CallableCredentials` are the
other sources; the second fits a vault of your own.
[Connectors](../guides/write-back.md#connectors) has the details.

## The application

The command line runs your code through one function, named in `HONEYGUIDE_APP`. It
takes the opened database and returns a `Runtime` with your workflows registered, or an
object with a `runtime` and a `plane` attribute when your workflows write to other
systems. It may be `async`. The function is where the rest of the configuration lives:

```python
--8<-- "examples/commands/refunds.py:app"
```

## Settings in code

| Object | Configures | Reference |
|---|---|---|
| `RuntimeSettings` | Leases, heartbeats, waits, retries of model calls, pinning, what the journal keeps, a default budget, what happens when code changes, the tenant of a run started without a scope. | [Workflows](../guides/workflows.md#settings) |
| `PlaneSettings` | Attempts, timeouts, approvals, blast radius, shadow mode, verification, rate limits and the circuit breaker of writes. | [Write-back](../guides/write-back.md#settings) |
| `MemorySettings` | Search and ranking, chunk sizes, retention, the detector, vectors, and who may review and erase. | [Memory](../guides/memory.md#settings) |
| A router configuration file | Providers, the model catalog, routing policy, the circuit breaker, health and the cache, and whether the gateway is in-process or remote. | [Routing](../guides/routing.md#configuration-files) |
| `gateway_app(router, api_keys=[...])` | The gateway service and the keys its callers send. | [The gateway service](../guides/routing.md#the-gateway-service) |
| `runtime.set_tenant_limits(...)` | How many runs of a tenant execute at once, its weight, or a pause. Stored in the database. | [Workers](../guides/workflows.md#workers) |
| Kill switches | Writes stopped for everything, a tenant, a connector, a workflow or an action. Stored in the database. | [Guards](../guides/write-back.md#guards) |

Settings that live in the database, tenant limits and kill switches, take effect in every
process without a restart. The others are read when your application builds its objects,
so a change needs the workers to restart.

## Secrets

- A router configuration file refuses `api_key`, `token`, `secret` and `password`
  entries. Name an environment variable in `api_key_env` instead.
- Keep the database password out of the command line's options: use
  `HONEYGUIDE_DATABASE_URL`.
- Traces hold what runs read and wrote. Use `--redact` and `--pii` when you export one;
  see [Secrets and personal data](../architecture/security.md#secrets-and-personal-data).
