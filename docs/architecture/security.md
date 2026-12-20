# Security model

Honeyguide assumes that a model can be talked into anything by the text it reads. It does
not try to make the model trustworthy. It limits what the model's output can cause: who a
run acts for is fixed outside the model, every piece of data keeps a label of where it
came from, every write to another system passes deterministic policy, and tenants are kept
apart in the database.

This page lists those controls, what each one relies on, and what is left to your
application. The guides have the details and runnable examples, and the
[security and compliance mapping](compliance.md) relates the controls to the OWASP Top 10
for Agentic Applications and to the EU AI Act.

## What Honeyguide assumes

| Assumed | Consequence |
|---|---|
| A model can be manipulated by text it reads, and can be wrong. | Nothing a model says changes who a run acts for, and a model never decides whether a write is allowed. |
| Text from outside the tenant may be written by an attacker: web pages, inbound email, form fields, uploaded documents, tool results. | Such text is labelled `external`, and a change it influenced needs a person under the default policy. |
| Your application authenticates its callers. | Honeyguide trusts the scope your code gives a run. It has no login of its own: the HTTP API and the MCP proxy check fixed keys, each bound to a tenant and a principal. |
| The database, the hosts that run workers, and their credentials are trusted. | Anyone who can write to the database can change runs, approvals and the ledger. |

A model that *says* something wrong without causing an action is outside this model, as
[SECURITY.md](https://github.com/agncrow/honeyguide/blob/main/SECURITY.md) explains.

## Who a run acts for

A `Scope` names the tenant, the person or service the run acts for (`Principal`, with
roles and groups), and optionally one customer account. Your code builds it from an
authenticated request and passes it when the run starts.

A run started without a scope, as in a script or a service with one customer, belongs to
the tenant `default` and acts for the service principal `system`. A service that serves
several tenants should switch that off with `RuntimeSettings(default_tenant=None)`: a
run started without a scope is then an error instead of a run in a tenant shared by
every such call.

- The scope is fixed for the life of the run. It is never read from model output.
- A handoff between agents cannot carry a tenant or a principal. A handoff class with
  such a field is refused when it is defined, and the runtime attaches both itself.
- Memory queries, the approval inbox and the action ledger always take a scope and only
  see its tenant.
- The runtime's look-ups (`get`, `trace`, `signal`, `cancel`, `retry`) take an optional
  scope. With one, a run of another tenant is reported as not found. Without one, they
  reach any run, which is meant for operators. Pass the scope in code that serves a
  tenant's users.
- A scope limited to one account reads that account's memory and nothing from other
  accounts. Asking for another account is an error.

The command line is an operator's tool for people who hold the database URL. It acts for
the tenant it is given. `run`, `runs list` and the `approvals` commands use the tenant
`default` when `--tenant` is left out, and commands such as `runs show` and `trace
export` reach any run.

## Where data came from

The runtime labels every piece of data with its source and a trust level: the run's input,
each field read from a system of record, each tool result, each retrieved memory item.

| Level | Meaning |
|---|---|
| `external` | Written outside the tenant. The default for a tool's result. |
| `user` | Entered by the authenticated user the run acts for. |
| `tenant_verified` | Structured data from the tenant's system of record, or content the tenant reviewed. |
| `system` | Configuration of the application: prompts, playbooks, policies. |

The labels travel with the data through the state, through handoffs and into anything an
agent proposes. Agent code does nothing for this, and a model cannot remove a label.
Labels are kept per node visit, not per value, which errs on the side of asking a person.

Two tools let text inform a change without letting it write the change:

- **A quarantine block** (`ctx.quarantine()`) keeps the labels of what was read inside
  the block. Only constrained values leave it: enums, numbers, booleans, strings checked
  against a strict pattern.
- **A constrained handoff** passes findings to the next agent in a message that has no
  room for free text.

Both check the shape of a value, not its truth. A wrong category still gets through.
[When text should inform a change](../guides/write-back.md#constrained-values) shows both.

**Injection detection** is a second line. `HeuristicInjectionDetector` scans text when it
is stored in memory and when it is retrieved. A flag only causes a review; the labels, not
the detector, are what keep outside text from causing a write on its own.
[Untrusted text](../guides/memory.md#untrusted-text) shows a planted instruction being
held.

## Writes to other systems

Honeyguide's path to a system of record is the action plane. An agent or a node proposes
an action, and the plane decides and writes, recording each stage in the ledger.

The runtime cannot see what the code inside a tool or a step does. A tool that calls an
API that changes data goes around every control in the table below, so keeping writes
out of tools and steps is a rule your code keeps, not one the runtime enforces. What the runtime
does enforce for tools:

- The model can call only the tools, actions and handoffs registered on the agent. Any
  other name returns an error to the model.
- Arguments are validated against the tool's signature before the tool runs.
- Every call is written to the journal and counts against the agent's `max_tool_calls`
  budget.
- The result carries the tool's trust label, `external` unless you declare another, so
  policy can see that a proposal depends on it.

For a write that goes through the action plane:

| Control | What it does |
|---|---|
| Schema and allowlist | Parameters must match the action's schema. Only fields on the action's allowlist that the target marks writable can change. The action's business rules must hold. |
| Policy | Deterministic rules in Python, [Open Policy Agent or Cedar](../guides/write-back.md#open-policy-agent-and-cedar), never a model. `OpaPolicy` denies when the server cannot be reached, unless you turn `fail_closed` off. |
| Approval | A person approves one exact change. By default, if the record changes before the write, the approval no longer applies and the person is asked again. The requester of a change cannot approve it unless `allow_self_approval` is set. |
| Kill switches | Stop writes for everything, one tenant, one connector, one workflow or one action. They live in the database, and are checked before an action reserves its place and again just before the write. |
| Blast radius | Caps how many records may be changed per tenant per hour, per workflow per hour and per run. |
| Conditional write | The target refuses the write if the record changed since the preview. The plane reads the record back to verify, and finds out what happened before it tries again. |
| Hash chain | Optional. Every stage entry of the ledger is linked into a hash chain per tenant, with a key kept outside the database, so [`honeyguide ledger verify`](../guides/commands.md#ledger) finds an entry changed, removed or added afterwards. |

The default policy, `default_policy()`:

- denies critical actions;
- asks a person for high-risk actions;
- asks a person for every delete;
- asks a person when the data behind the change was flagged as a suspected injection;
- asks a person for medium-risk actions influenced by free text from outside the tenant;
- allows everything else.

[Safe actions](../guides/write-back.md) covers each control.

## Over HTTP and MCP

The [HTTP API](../guides/server.md) and the [governed MCP proxy](../guides/mcp.md) let other
programs start runs, decide approvals and call tools. They add these controls:

- **Keys.** Every request carries a key, and the key fixes the tenant and the principal
  the request acts for. Only a key marked `acts_for_users`, meant for a front end that signs
  its users in itself, may name a person in a header. The services refuse to start
  without keys; only the HTTP API can be told outright to serve without them, for a test.
- **Other sites.** A browser request from another site is refused, so a page elsewhere
  cannot ride on the sign-in of a proxy in front of the service. The approvals page sends a
  strict content security policy, cannot be framed, and writes what it shows as text, never
  as HTML. A key typed into the page stays in that browser tab.
- **Signatures.** Webhooks are signed with HMAC-SHA256 over a timestamp and the body, and
  a receiver refuses a request signed more than five minutes away. Presses of Slack's
  buttons are checked with the Slack app's signing secret before anything is decided.
- **The proxy.** Over stdio it acts for the person who started it. A server's annotations
  are its own claims, so a tool without them is a write, and what read tools answer is
  labelled `external` unless you say otherwise.

The services speak plain HTTP and listen on 127.0.0.1 by default. Put TLS in front of
them before they listen anywhere else.

## Memory

| Control | What it does |
|---|---|
| Tenants | No query reaches another tenant's items. On Postgres, row-level security enforces this a second time on the memory tables. |
| Access lists | An item with an access list is visible only to callers who hold one of its identities: `user:<id>`, `role:<name>`, `group:<name>`. A hidden item is not counted or mentioned. |
| Trust filter | A query can set `min_trust`, and less trusted text is never retrieved. |
| Write policy and review | Writes to memory pass a policy and can be held for a reviewer. |
| Forgetting | One call erases everything stored about one person, in every layer and version, and needs the role `memory_admin`. A retention time per layer stops old items from being retrieved, and `purge_expired` deletes them. |

Row-level security only works for a database role that is not a superuser and has no
`BYPASSRLS`. It covers the memory tables only. The other tables rely on the framework's
own queries, which filter by the scope they are given.
[Access control and authorization](../guides/memory.md#who-can-read-what) has the example.

## Secrets and personal data

**Provider keys.** A [configuration file](../guides/routing.md#configuration-files) refuses
`api_key`, `token`, `secret` and `password` entries. Put the key in an environment
variable and name the variable in `api_key_env`.

**The gateway service.** Workers that should not hold provider keys can call one
[gateway service](../guides/routing.md#the-gateway-service). Callers send a bearer token,
and the service refuses to start without keys unless told otherwise. The service believes
the scope a caller sends, so give keys only to your own workers and keep the service off
the public network.

**The journal holds what the run saw.** Every call's output is recorded: model answers,
tool results, records read from systems of record, retrieved memory. Call inputs,
including prompts, are recorded too unless `RuntimeSettings(journal_inputs=False)` keeps
only their hashes. Protect the database like the systems the data came from.

**What models see.** With [`RedactPII`](../guides/agents.md#hooks-around-model-calls)
among the runtime's model hooks, e-mail addresses, phone numbers and US social security
numbers are replaced with placeholders before a request leaves the process, so model
providers do not get them, and neither does the journal's record of model calls. The
answer gets the values back, so the state, tool calls and proposed actions still hold
them. The patterns find what they describe: names and street addresses in free text are
not found.

- The journal is append-only. Only [`honeyguide prune`](../guides/commands.md#prune)
  deletes it, for runs that ended before the time you give, and nothing prunes it on its
  own.
- Erasing a person from memory does not remove what earlier runs read about them from
  the journal.

**Traces you export.** `honeyguide trace export --redact` masks passwords, keys and
tokens, and `--pii` also masks e-mail addresses, phone numbers and US social security
numbers. `trace view` and `trace diff` take the same flags. Without them the file holds
everything.
In code, `trace.redacted()` returns a masked copy.

## What you provide

- Authentication of the people and services that start runs, approve changes and call
  your application, and the keys of the HTTP API and the MCP proxy: kept as secrets, one
  for each caller, and replaced when they leak.
- TLS in front of the HTTP API and the MCP proxy.
- The scope of each run, built from that authentication.
- A database role for workers that is not a superuser, so row-level security applies.
- Network access controls for the database and the gateway service.
- Encryption of the database at rest, backups and their retention.
- Risk classes for your actions, and a policy that fits your business.

## Reporting a problem

Please report a vulnerability privately, as
[SECURITY.md](https://github.com/agncrow/honeyguide/blob/main/SECURITY.md) describes,
not in a public issue.
