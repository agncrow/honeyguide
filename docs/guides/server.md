# HTTP API and approvals

Workflows are started, followed and steered from Python, and from the
[command line](commands.md). Other programs need the same over HTTP: a web front end that
starts a run when a form is sent, a chat app that shows a person what waits for their
approval, a service that wants to know when a run has failed. `honeyguide.server` puts a
runtime, and the action plane of an application that writes, behind HTTP:

- **Runs.** Start a run, read it, follow its events as they are written, signal it, cancel
  or retry it, and publish application events.
- **Approvals.** List what waits for a person, show the exact change, approve or reject
  it. A small page at `/inbox` does the same in a browser, and Slack can carry the same
  buttons.
- **Webhooks.** Other systems are told when a run ends and when an approval is asked for
  or decided, in signed requests.
- **Traces.** The trace of each run that ends goes to an OpenTelemetry collector.

The service is an ASGI application that needs nothing beyond Honeyguide itself.
`honeyguide serve` runs it with uvicorn, which `pip install "honeyguide[server]"` installs.

The example on this page is `examples/server/runs_and_approvals.py`. Its output is recorded
and checked by the test suite. It drives the service in the same process through httpx, so
nothing listens on a port.

## A run and its approval over HTTP

A CRM sync service starts a run that moves a lead to another sales region. That is a
high-risk change, so the run waits for a person. Dana, an approver, finds the request in her
inbox, sees the exact change and approves it. A webhook receiver is told about each step.

Each caller has a key of its own. A key belongs to a tenant and acts as a principal:

```python
--8<-- "examples/server/runs_and_approvals.py:keys"
```

The service is the runtime, its action plane and the keys:

```python
--8<-- "examples/server/runs_and_approvals.py:app"
```

The sync service starts the run. An idempotency key makes a request that is sent again
start nothing new:

```python
--8<-- "examples/server/runs_and_approvals.py:start"
```

Dana approves with the hash of the change she was shown, so a change that moved in the
meantime is not the one decided:

```python
--8<-- "examples/server/runs_and_approvals.py:approve"
```

```text
--8<-- "examples/server/expected/runs_and_approvals.txt"
```

## Serve it

`honeyguide serve` serves your application, with the key in `HONEYGUIDE_API_KEY` for the
tenant `--tenant` names, and executes runs in the same process with `--worker`:

```console
$ export HONEYGUIDE_API_KEY=...
$ honeyguide serve --tenant acme --worker
```

It takes more from attributes of your application: `api_keys`, a list of more keys such as
one for each person who decides; `webhooks`; `slack`; and `targets`. The
[command line reference](commands.md#serve) has its options.

Ctrl-C or SIGTERM stops it. It takes no more requests, ends the event streams that clients
have open, and gives the runs its worker executes up to 20 seconds to reach a checkpoint. What
is left goes back to the queue, and the exit code is 0. A second Ctrl-C does not wait.

In your own code, `api_app(runtime, plane=plane, api_keys=[...])` returns the ASGI
application. Run it with any ASGI server. Webhooks, Slack and traces are sent while it runs,
from the start of the server to its end; the server tells it when through ASGI's lifespan
messages, which uvicorn sends by default.

An ASGI server that is told to stop waits for the answers it is still sending, and the stream
of a run's events is open until the run ends. Give your server a limit, such as uvicorn's
`--timeout-graceful-shutdown 10`, or call the application's `end_streams()` when the server
is told to stop.

## Keys and who a request acts for

Every request but `GET /v1/health` carries a key, as `Authorization: Bearer <key>`. Without
keys, `api_app` refuses to start, unless `allow_anonymous=True` lets requests without a key
act as the principal `anonymous` of the `default` tenant, for a test.

| `ApiKey` field | Meaning |
|---|---|
| `key` | The secret. |
| `tenant` | The tenant of every request made with the key. `None` lets each request name its tenant in a `Honeyguide-Tenant` header, for a service in front of many tenants that has already checked who may act for which. |
| `principal`, `roles` | Who the requests act as. Runs started with the key are started for this principal, and decisions on approvals are recorded as its own. `api` with no roles by default. |
| `acts_for_users` | The key belongs to a front end that signs its users in itself. A request may name the person in a `Honeyguide-User` header, with their roles in `Honeyguide-Roles`, separated by commas, and acts as that person. Give such a key only to code you run. |

A run or an approval request of another tenant is reported as not found. A browser request
from another site is refused, so a page elsewhere cannot use the sign-in of a proxy in front
of the service.

## Runs

| Route | What it does |
|---|---|
| `POST /v1/runs` | Start a run. Body: `workflow` and `input`, and optionally `version`, `tags`, `idempotency_key` (or an `Idempotency-Key` header), `priority`, `budget`, `start_at`, `mode` (`live` or `shadow`) and `input_trust`. Answers the run, with status 201. |
| `GET /v1/runs` | The tenant's newest runs. Query: `status`, `workflow`, `limit`. |
| `GET /v1/runs/{run_id}` | One run: its status, result, error, usage and times. |
| `GET /v1/runs/{run_id}/events` | The run's journal, after `?after=<seq>`, with the run's status. As server-sent events, see below. |
| `GET /v1/runs/{run_id}/trace` | Everything the run did, in the format evaluations read. |
| `POST /v1/runs/{run_id}/signals` | Send a signal. Body: `name`, `payload`, `dedupe_key`. |
| `POST /v1/runs/{run_id}/cancel` | Cancel the run. |
| `POST /v1/runs/{run_id}/retry` | Put a failed, stopped or escalated run back in the queue. Body: `discard_in_flight`, optional. |
| `POST /v1/events/{name}` | Publish an application event to the workflows that subscribed to it. Body: `payload`, `dedupe_key`. Answers the runs it started. |
| `GET /v1/me` | The tenant and the principal the key acts as. |
| `GET /v1/health` | `{"status": "ok"}`, without a key. |

The input of a run counts as the caller's own words, as it does for `Runtime.start`. Send
`"input_trust": "external"` when it was written outside the tenant, such as the text of a
web form or an inbound email, so that policy treats it as such.

### Follow a run's events

With `Accept: text/event-stream`, `GET /v1/runs/{run_id}/events` sends the events as they
are written, until the run ends. Each event has its `seq` as its id, so a client whose
connection broke sends `Last-Event-ID` and continues where it was. The last event, `end`,
holds the run. A stream that ends without it was cut short, for example because the service
was restarted, and is continued in the same way. A comment line every 15 seconds keeps a
quiet stream open.

```console
$ curl -N -H "Authorization: Bearer $KEY" -H "Accept: text/event-stream" \
    http://127.0.0.1:8000/v1/runs/run_.../events
```

## Decide approvals

| Route | What it does |
|---|---|
| `GET /v1/approvals` | The tenant's requests, oldest first. Query: `status` (`pending` by default, `all` for any) and `limit`. |
| `GET /v1/approvals/inbox` | The pending requests the caller may decide and has not decided yet. |
| `GET /v1/approvals/{approval_id}` | One request: the action, the exact change, the risk, why a person must decide, and the agent's own reason. |
| `POST /v1/approvals/{approval_id}/approve` | Approve. Body: `comment`, and `diff_hash` to make sure the change approved is the one the person was shown. |
| `POST /v1/approvals/{approval_id}/reject` | Reject. The same body. |

The rules are the ones that hold anywhere else: only an approver of the request may decide,
by default nobody approves their own request, and a request that needs several approvers
stays pending until enough have. A request that was already decided, or whose change is no longer the one
shown, answers 409. Somebody who may not decide gets 403. A decided write goes on at once.

### The approvals page

`GET /inbox` serves a page where a person decides the requests waiting for them. Each shows
what the agent wants to do, why a person must decide, the exact change field by field, and
the agent's own reason, marked as not checked. Approve and Reject send the hash of the
change shown.

A person signs in with a key of their own, such as
`ApiKey(key, tenant="acme", principal="dana", roles=("approver",))`. The page keeps it in the
browser tab and forgets it when the tab is closed. Behind a sign-in proxy that adds a key
with `acts_for_users` and the `Honeyguide-User` and `Honeyguide-Roles` headers, replacing
any the browser sent, the page needs no key: people sign in the way they sign in to your
other tools. `approvals_page=False` turns the page off.

### Approvals in Slack

`SlackApprovals` posts each request for approval to a Slack channel, with buttons to approve
or reject it:

```python
import os

from honeyguide.core import Principal
from honeyguide.server import SlackApprovals, api_app

slack = SlackApprovals(
    token=os.environ["SLACK_BOT_TOKEN"],
    signing_secret=os.environ["SLACK_SIGNING_SECRET"],
    channel="C0123456789",
    tenant="acme",
    people={"U024BE7LH": Principal(id="dana", roles=("approver",))},
)
app = api_app(runtime, plane=plane, api_keys=api_keys, slack=slack)
```

To set it up in Slack, create an app with the bot scope `chat:write`, install it in the
workspace and invite it to the channel. Turn on Interactivity and set its Request URL to
`https://<your service>/v1/slack/interactions`. The bot token (`xoxb-...`) and the app's
signing secret go to `SlackApprovals`.

The message shows what the agent wants to do, the risk, why a person must decide, the exact
change and the agent's reason, marked as not checked. A Slack message has room for so much:
of a long change it shows a part, says so, and names where to see all of it, the approvals
page or `honeyguide approvals show`. When someone presses a button, Slack
calls the service, which checks the call with the signing secret, looks the Slack user up in
`people` (or asks `resolve`, an async function, for a directory lookup) and records the
decision as that person, under the same rules as anywhere else. Anyone who may not decide is
told so in a message only they see. When a request is decided anywhere, runs out of time, or
is closed because the record changed, the message says so and its buttons go away. One
`SlackApprovals` serves one tenant and channel; a service can have several.

## Webhooks

A webhook is told when a run ends and when an approval is asked for or decided:

```python
import os

from honeyguide.server import Webhook

Webhook(
    "https://ops.example.com/honeyguide",
    secret=os.environ["WEBHOOK_SECRET"],
    events=["run.failed", "approval.*"],
)
```

| Option | Meaning |
|---|---|
| `secret` | Signs every request, so the receiver can tell it came from you. At least 16 characters. |
| `events` | The event types to send, by name or with a wildcard such as `run.*`. All of them when not given. |
| `tenants` | Only events of these tenants. All tenants when not given. |
| `name` | A stable name. Deliveries are recorded under it, so changing the URL of a named webhook keeps its unsent deliveries. |
| `headers` | Added to every request, for a receiver that wants a key of its own. |

| Event | When |
|---|---|
| `run.completed`, `run.failed`, `run.stopped`, `run.escalated`, `run.cancelled` | A run in `live` mode ended. `data` holds the run's id, workflow, status, result, error, usage, tags and times. |
| `approval.requested` | A person is asked to approve a change. `data` holds the request's id, action, summary, risk, run, who may approve, how many must, and when it expires. It does not hold the change: fetch the request to show it. |
| `approval.approved`, `approval.rejected`, `approval.expired`, `approval.void` | A request was decided, ran out of time, or was closed because the record changed. |

Each request is a `POST` of a JSON body with `id`, `type`, `created_at`, `tenant_id` and
`data`, and these headers: `Honeyguide-Event-Id` and `Honeyguide-Event-Type`;
`Honeyguide-Timestamp`, when it was signed; and `Honeyguide-Signature`, `v1=` and the hex
HMAC-SHA256 of `"{timestamp}.{body}"` with the secret. A receiver checks it on the raw body,
before it parses anything:

```python
--8<-- "examples/server/runs_and_approvals.py:receiver"
```

`verify_signature` also refuses a request signed more than five minutes away from now, so a
recorded request cannot be played back later.

The service finds what happened by reading the database, so it sees the runs and approvals
of every worker. It records each delivery before sending it and sends it again until the
receiver answers with a 2xx status: after 5 seconds, 30 seconds, 2 minutes, 10 minutes, 30
minutes, and then every hour, for 25 attempts, about a day. A receiver can get the same event
twice, so it should recognise a repeat by the event id. Each webhook is served on its own, so
a receiver that is down does not hold up the others. Events are sent in the order they
happened, but one that has to be sent again arrives after later ones: where the order
matters, go by `created_at`. Events from before the service first ran are not sent.
`honeyguide serve` also sends to `HONEYGUIDE_WEBHOOK_URL` with `HONEYGUIDE_WEBHOOK_SECRET`.

To send webhooks from a process of your own, run a `WebhookDispatcher`:

```python
dispatcher = WebhookDispatcher(db, [Webhook(url, secret=secret)])
await dispatcher.migrate()
await dispatcher.run()  # until cancelled
```

Any number of dispatchers can share a database. `dispatcher.deliveries(status="failed")`
lists what was given up on, `dispatcher.redeliver(webhook_id, event_id)` sends one again, and
[`honeyguide prune`](commands.md#prune) deletes old delivery records.

## Traces

When `OTEL_EXPORTER_OTLP_ENDPOINT` is set, `honeyguide serve` and `honeyguide worker` send
the trace of every run that ends to an OpenTelemetry collector. In your own service, pass an
`OtlpExporter` to `api_app(..., targets=[...])`. [Debugging and tracing](debugging.md#logs-and-spans)
has the variables it reads.

## Errors

Errors come back as `{"error": {"type": ..., "message": ...}}`:

| Status | Type | When |
|---|---|---|
| 400 | `invalid_request` | The request cannot be read: a body that is not a JSON object, or a query with an unknown value. JSON has no `NaN` and no `Infinity`. |
| 401 | `unauthorized` | No key, or a key the service does not know. |
| 403 | `forbidden` | The key may not do this, such as deciding a request it does not approve. |
| 404 | `not_found` | No such run or request in the key's tenant. |
| 409 | `conflict` | The request was already decided, or the change is not the one shown. |
| 413 | `invalid_request` | The body is larger than 1 MiB, or than the `max_body_bytes` of `api_app`. |
| 422 | `invalid_request` | A field of the body is missing or not valid, such as an idempotency key of more than 1,000 bytes. |
| 422 | `invalid_input` | The input of a run does not fit the workflow's state. |
| 423 | `kill_switch` | A kill switch stops it. |
| 429 | `rate_limited` | A rate limit was reached. |

## Limits

- **Keys are fixed.** The service checks static keys. Single sign-on goes in front of it, as
  a sign-in proxy with an `acts_for_users` key.
- **The service has no rate limit of its own.** Put it behind your load balancer or gateway.
- **Escalations send no event.** An approval request that escalates after its timeout gets
  no webhook of its own.
- **Slack is tested against a stand-in.** The tests check the messages, signatures and
  buttons against a mocked Slack API, not a live workspace.
- **The approvals page** was checked by hand in Chromium. No browser test runs in CI.
