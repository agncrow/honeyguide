# Examples

Every example on this page is a file in the repository that you can run. Their output is
recorded next to them and checked by the test suite on every commit, so what you see here
is what the code prints.

To run them, [install Honeyguide from the repository](getting-started/installation.md#install) and
run the commands from the repository root. None of them needs a database server or an
API key: they use SQLite, a scripted model or a scripted model provider where a model is
involved, and the simulated CRM where a system of record is involved.

- [Quickstart examples](#quickstart-examples): workflows, agents, crashes, waiting and
  replay.
- [Write-back examples](#write-back-examples): changing records in another system
  through the action plane.
- [Memory examples](#memory-examples): storing, retrieving and forgetting, and what
  untrusted text in memory does to a write.
- [Routing examples](#routing-examples): choosing a model for each call, failures,
  budgets, checked output, caches and the provider adapters.
- [Evaluation examples](#evaluation-examples): suites, checks and scores, a baseline and
  a gate, recorded runs as cases, judges and people, and models compared on a task.
- [Testing examples](#testing-examples): tests for a workflow, for governed writes and
  for memory.
- [A small application for the command line](#a-small-application-for-the-command-line):
  what the `honeyguide` command needs from your code.
- [The reference application](#reference-application): lead assignment against a
  simulated CRM, with all five areas together.

## Quickstart examples

| Example | What it shows |
|---|---|
| [`first_workflow.py`](#a-first-workflow) | State, steps, nodes, a graph and the journal. |
| [`crash_and_resume.py`](#crash-and-resume) | A worker process is killed and another one finishes the run. |
| [`wait_for_a_person.py`](#wait-for-a-person) | A run parks until a person answers, then routes on the answer. |
| [`parallel_branches.py`](#parallel-branches) | Parallel branches, fan-out over a list, and a join. |
| [`agent_with_tools.py`](#an-agent-with-tools) | An agent with a tool, a typed answer and a budget. |
| [`two_agents.py`](#two-agents) | Two agents and a typed handoff between them. |
| [`replay_a_run.py`](#replay-a-run) | Replaying a recorded run, and forking it. |

### A first workflow

```bash
uv run python examples/quickstart/first_workflow.py
```

??? example "Source"

    ```python
    --8<-- "examples/quickstart/first_workflow.py"
    ```

```text
--8<-- "examples/quickstart/expected/first_workflow.txt"
```

### Crash and resume

The script starts a child process that executes a workflow and is killed part of the
way through. A second worker takes the run over. It does this twice, to show the
difference between a step whose result had reached the journal and a step that was
still in flight.

```bash
uv run python examples/quickstart/crash_and_resume.py
```

??? example "Source"

    ```python
    --8<-- "examples/quickstart/crash_and_resume.py"
    ```

```text
--8<-- "examples/quickstart/expected/crash_and_resume.txt"
```

### Wait for a person

```bash
uv run python examples/quickstart/wait_for_a_person.py
```

??? example "Source"

    ```python
    --8<-- "examples/quickstart/wait_for_a_person.py"
    ```

```text
--8<-- "examples/quickstart/expected/wait_for_a_person.txt"
```

### Parallel branches

```bash
uv run python examples/quickstart/parallel_branches.py
```

??? example "Source"

    ```python
    --8<-- "examples/quickstart/parallel_branches.py"
    ```

```text
--8<-- "examples/quickstart/expected/parallel_branches.txt"
```

### An agent with tools

```bash
uv run python examples/quickstart/agent_with_tools.py
```

??? example "Source"

    ```python
    --8<-- "examples/quickstart/agent_with_tools.py"
    ```

```text
--8<-- "examples/quickstart/expected/agent_with_tools.txt"
```

### Two agents

```bash
uv run python examples/quickstart/two_agents.py
```

??? example "Source"

    ```python
    --8<-- "examples/quickstart/two_agents.py"
    ```

```text
--8<-- "examples/quickstart/expected/two_agents.txt"
```

### Replay a run

```bash
uv run python examples/quickstart/replay_a_run.py
```

??? example "Source"

    ```python
    --8<-- "examples/quickstart/replay_a_run.py"
    ```

```text
--8<-- "examples/quickstart/expected/replay_a_run.txt"
```

## Write-back examples

These scripts change records in the simulated CRM through the action plane. The
[write-back guide](guides/write-back.md) explains each behaviour they show.

| Example | What it shows |
|---|---|
| [`first_action.py`](#a-first-governed-write) | Declaring an action, proposing it from a node, and reading the ledger. |
| [`approve_a_change.py`](#approve-a-change) | A person approves one exact change, and is asked again when the record changes. |
| [`untrusted_text.py`](#untrusted-text) | An agent is told what to do by text in a record, and policy sends the change to a person. |
| [`constrained_values.py`](#constrained-values) | Text from an outsider informs a change without steering it: a quarantine block, and a handoff with no room for text. |
| [`outside_a_workflow.py`](#outside-a-workflow) | The action plane without the runtime: idempotency keys, policy rules, shadow mode and guards. |
| [`when_the_target_misbehaves.py`](#when-the-target-misbehaves) | Lost responses, rate limits, outages, an outcome nobody can know, and undoing a write. |
| [`crash_during_a_write.py`](#a-crash-during-a-write) | A worker process is killed on both sides of a write, and the record is changed once. |

### A first governed write

```bash
uv run python examples/write-back/first_action.py
```

??? example "Source"

    ```python
    --8<-- "examples/write-back/first_action.py"
    ```

```text
--8<-- "examples/write-back/expected/first_action.txt"
```

### Approve a change

```bash
uv run python examples/write-back/approve_a_change.py
```

??? example "Source"

    ```python
    --8<-- "examples/write-back/approve_a_change.py"
    ```

```text
--8<-- "examples/write-back/expected/approve_a_change.txt"
```

### Untrusted text

The model in this example is scripted to follow an instruction that an outsider typed
into a lead's description. The agent's code has no defence against that. The change is
stopped by policy, which knows where the data behind the proposal came from.

```bash
uv run python examples/write-back/untrusted_text.py
```

??? example "Source"

    ```python
    --8<-- "examples/write-back/untrusted_text.py"
    ```

```text
--8<-- "examples/write-back/expected/untrusted_text.txt"
```

### Constrained values

The same description and the same scripted model as above. This time the text is read
in a quarantine block, or by an agent that can only pass on a segment and a number, so
the code that chooses the owner never has it. The last part shows the same two agents
with a handoff that has a text field: the instruction travels along, and policy asks a
person. [When text should inform a change](guides/write-back.md#constrained-values) and
[constrained handoffs](guides/agents.md#constrained-handoffs) explain both ways.

```bash
uv run python examples/write-back/constrained_values.py
```

??? example "Source"

    ```python
    --8<-- "examples/write-back/constrained_values.py"
    ```

```text
--8<-- "examples/write-back/expected/constrained_values.txt"
```

### Outside a workflow

```bash
uv run python examples/write-back/outside_a_workflow.py
```

??? example "Source"

    ```python
    --8<-- "examples/write-back/outside_a_workflow.py"
    ```

```text
--8<-- "examples/write-back/expected/outside_a_workflow.txt"
```

### When the target misbehaves

```bash
uv run python examples/write-back/when_the_target_misbehaves.py
```

??? example "Source"

    ```python
    --8<-- "examples/write-back/when_the_target_misbehaves.py"
    ```

```text
--8<-- "examples/write-back/expected/when_the_target_misbehaves.txt"
```

### A crash during a write

The script starts a worker as a child process and kills it in the middle of a write,
once before the request was sent and once after the CRM applied it. A second worker
finishes the run each time. It takes a few seconds, because the second worker waits for
the dead worker's claim on the write to expire.

```bash
uv run python examples/write-back/crash_during_a_write.py
```

??? example "Source"

    ```python
    --8<-- "examples/write-back/crash_during_a_write.py"
    ```

```text
--8<-- "examples/write-back/expected/crash_during_a_write.txt"
```

## Memory examples

These scripts store and retrieve memory. The [memory guide](guides/memory.md) explains
each behaviour they show.

| Example | What it shows |
|---|---|
| [`first_retrieval.py`](#a-first-retrieval) | Storing documents, retrieving them from a node, and replaying the run after memory changed. |
| [`who_can_read.py`](#who-can-read-what) | Tenants, access lists, accounts, and filters on trust and metadata. |
| [`live_facts_and_playbooks.py`](#live-facts-and-playbooks) | One query over a live record, a playbook file and stored notes, trimmed to a token budget. |
| [`governed_writes.py`](#governed-memory-writes) | A node writes to memory: versions, a write policy, the review queue, revert and the audit trail. |
| [`untrusted_context.py`](#untrusted-context) | Outside text in memory makes a write wait for a person, and an injected instruction is held back. |
| [`agent_with_memory.py`](#an-agent-with-memory) | An agent retrieves before it answers, and what the model is sent. |
| [`precomputed_summaries.py`](#precomputed-summaries) | A summary computed on an event, invalidated when its source changes, and refreshed on a schedule. |
| [`episodes_and_erasure.py`](#episodes-and-erasure) | Finished runs as episodes, erasing everything about one person, and retention. |

### A first retrieval

```bash
uv run python examples/memory/first_retrieval.py
```

??? example "Source"

    ```python
    --8<-- "examples/memory/first_retrieval.py"
    ```

```text
--8<-- "examples/memory/expected/first_retrieval.txt"
```

### Who can read what

```bash
uv run python examples/memory/who_can_read.py
```

??? example "Source"

    ```python
    --8<-- "examples/memory/who_can_read.py"
    ```

```text
--8<-- "examples/memory/expected/who_can_read.txt"
```

### Live facts and playbooks

The playbooks are the two files in `examples/memory/playbooks`.

```bash
uv run python examples/memory/live_facts_and_playbooks.py
```

??? example "Source"

    ```python
    --8<-- "examples/memory/live_facts_and_playbooks.py"
    ```

```text
--8<-- "examples/memory/expected/live_facts_and_playbooks.txt"
```

### Governed memory writes

```bash
uv run python examples/memory/governed_writes.py
```

??? example "Source"

    ```python
    --8<-- "examples/memory/governed_writes.py"
    ```

```text
--8<-- "examples/memory/expected/governed_writes.txt"
```

### Untrusted context

The same node assigns three leads. What changes between the runs is what memory holds.
The node's code has no check for where text came from. The second write waits for a
person because policy knows that outside text had reached the run.

```bash
uv run python examples/memory/untrusted_context.py
```

??? example "Source"

    ```python
    --8<-- "examples/memory/untrusted_context.py"
    ```

```text
--8<-- "examples/memory/expected/untrusted_context.txt"
```

### An agent with memory

```bash
uv run python examples/memory/agent_with_memory.py
```

??? example "Source"

    ```python
    --8<-- "examples/memory/agent_with_memory.py"
    ```

```text
--8<-- "examples/memory/expected/agent_with_memory.txt"
```

### Precomputed summaries

```bash
uv run python examples/memory/precomputed_summaries.py
```

??? example "Source"

    ```python
    --8<-- "examples/memory/precomputed_summaries.py"
    ```

```text
--8<-- "examples/memory/expected/precomputed_summaries.txt"
```

### Episodes and erasure

```bash
uv run python examples/memory/episodes_and_erasure.py
```

??? example "Source"

    ```python
    --8<-- "examples/memory/episodes_and_erasure.py"
    ```

```text
--8<-- "examples/memory/expected/episodes_and_erasure.txt"
```

## Routing examples

These scripts send model calls through the router. The providers in them are scripted, so
the scripts decide what each model answers and when it fails. The
[routing guide](guides/routing.md) explains each behaviour they show.

| Example | What it shows |
|---|---|
| [`first_route.py`](#a-first-route) | A catalog, a router, one call, and how the order of the models is decided. |
| [`when_models_fail.py`](#when-models-fail) | A rate limit, a single failure and an outage of every provider, and what the router does in each. |
| [`policies.py`](#policies) | Task settings, tenant rules such as data residency, what a request needs, and the reason for every model that is ruled out. |
| [`budgets.py`](#budgets) | A budget per tenant and per workflow: steering towards cheaper models, refusing a call, and a new window. |
| [`structured.py`](#structured-output-checks-and-cascades) | Answers held to a JSON Schema and to a check, a cascade that asks a small model first, and a model that declines. |
| [`rules_and_caches.py`](#rules-and-caches) | A rule that answers without a model, the exact cache and the semantic cache. |
| [`speed.py`](#speed) | A timeout, a hedged call, and a model that loses its place after it became slow. |
| [`quality.py`](#measured-quality) | Pass rates from evaluation runs as a score and as a floor, with few runs, and per tenant. |
| [`on_the_runtime.py`](#routing-on-the-runtime) | The router as the runtime's gateway: a run that stays on its model, a tenant out of budget, and a rate limit that parks the run. |
| [`streaming_and_embeddings.py`](#streaming-and-embeddings) | A streamed answer, a stream that breaks, and embedding models that share a vector space. |
| [`real_providers.py`](#real-providers) | A gateway built from a configuration file with the Claude adapter and an OpenAI-compatible server, and an adapter of your own. |
| [`gateway_service.py`](#the-gateway-service) | The gateway behind HTTP, a client that raises the same errors, and a worker configured for remote mode. |

### A first route

```bash
uv run python examples/routing/first_route.py
```

??? example "Source"

    ```python
    --8<-- "examples/routing/first_route.py"
    ```

```text
--8<-- "examples/routing/expected/first_route.txt"
```

### When models fail

```bash
uv run python examples/routing/when_models_fail.py
```

??? example "Source"

    ```python
    --8<-- "examples/routing/when_models_fail.py"
    ```

```text
--8<-- "examples/routing/expected/when_models_fail.txt"
```

### Policies

```bash
uv run python examples/routing/policies.py
```

??? example "Source"

    ```python
    --8<-- "examples/routing/policies.py"
    ```

```text
--8<-- "examples/routing/expected/policies.txt"
```

### Budgets

```bash
uv run python examples/routing/budgets.py
```

??? example "Source"

    ```python
    --8<-- "examples/routing/budgets.py"
    ```

```text
--8<-- "examples/routing/expected/budgets.txt"
```

### Structured output, checks and cascades

```bash
uv run python examples/routing/structured.py
```

??? example "Source"

    ```python
    --8<-- "examples/routing/structured.py"
    ```

```text
--8<-- "examples/routing/expected/structured.txt"
```

### Rules and caches

```bash
uv run python examples/routing/rules_and_caches.py
```

??? example "Source"

    ```python
    --8<-- "examples/routing/rules_and_caches.py"
    ```

```text
--8<-- "examples/routing/expected/rules_and_caches.txt"
```

### Speed

It takes a little over half a second, because timeouts and the hedge delay are real time.

```bash
uv run python examples/routing/speed.py
```

??? example "Source"

    ```python
    --8<-- "examples/routing/speed.py"
    ```

```text
--8<-- "examples/routing/expected/speed.txt"
```

### Measured quality

```bash
uv run python examples/routing/quality.py
```

??? example "Source"

    ```python
    --8<-- "examples/routing/quality.py"
    ```

```text
--8<-- "examples/routing/expected/quality.txt"
```

### Routing on the runtime

```bash
uv run python examples/routing/on_the_runtime.py
```

??? example "Source"

    ```python
    --8<-- "examples/routing/on_the_runtime.py"
    ```

```text
--8<-- "examples/routing/expected/on_the_runtime.txt"
```

### Streaming and embeddings

```bash
uv run python examples/routing/streaming_and_embeddings.py
```

??? example "Source"

    ```python
    --8<-- "examples/routing/streaming_and_embeddings.py"
    ```

```text
--8<-- "examples/routing/expected/streaming_and_embeddings.txt"
```

### Real providers

It makes no network call: building a provider only stores its settings.

```bash
uv run python examples/routing/real_providers.py
```

??? example "Source"

    ```python
    --8<-- "examples/routing/real_providers.py"
    ```

??? example "Configuration: production.toml"

    ```toml
    --8<-- "examples/routing/production.toml"
    ```

```text
--8<-- "examples/routing/expected/real_providers.txt"
```

### The gateway service

The client talks to the service inside the script, without a network.

```bash
uv run python examples/routing/gateway_service.py
```

??? example "Source"

    ```python
    --8<-- "examples/routing/gateway_service.py"
    ```

??? example "Configuration: gateway.toml"

    ```toml
    --8<-- "examples/routing/gateway.toml"
    ```

```text
--8<-- "examples/routing/expected/gateway_service.txt"
```

## Evaluation examples

These scripts run eval suites. The systems under test and the judges in them are
scripted, so the scripts decide what is answered. The
[evaluation guide](guides/evals.md) explains each behaviour they show.

| Example | What it shows |
|---|---|
| [`first_suite.py`](#a-first-suite) | A suite of cases run five times each against a function, pass rates with intervals, and a result saved to a file. |
| [`scores_and_rubric.py`](#scores-and-the-rubric) | Checks of your own, weights, a hard check, and how the scores of an attempt become a verdict. |
| [`baseline_and_gate.py`](#a-baseline-and-a-gate) | A baseline, a later result compared with it case by case, and a gate with and without minimum pass rates. |
| [`recorded_runs.py`](#recorded-runs-as-cases) | The trace of a run as three eval cases, and a change to a model that one of them catches. |
| [`judges_and_reviews.py`](#judges-and-reviews) | A model as a judge, a review queue for people, and how often the judge agrees with them. |
| [`models_for_a_task.py`](#models-for-a-task) | One suite run against two models, and the router choosing the cheaper one once it has been measured. |

### A first suite

```bash
uv run python examples/evals/first_suite.py
```

??? example "Source"

    ```python
    --8<-- "examples/evals/first_suite.py"
    ```

```text
--8<-- "examples/evals/expected/first_suite.txt"
```

### Scores and the rubric

```bash
uv run python examples/evals/scores_and_rubric.py
```

??? example "Source"

    ```python
    --8<-- "examples/evals/scores_and_rubric.py"
    ```

```text
--8<-- "examples/evals/expected/scores_and_rubric.txt"
```

### A baseline and a gate

The sorter in this example gets a case wrong with a set probability. The random numbers
are seeded per attempt, so the script prints the same every time.

```bash
uv run python examples/evals/baseline_and_gate.py
```

??? example "Source"

    ```python
    --8<-- "examples/evals/baseline_and_gate.py"
    ```

```text
--8<-- "examples/evals/expected/baseline_and_gate.txt"
```

### Recorded runs as cases

The run that is recorded is a run of the [reference application](#reference-application).

```bash
uv run python examples/evals/recorded_runs.py
```

??? example "Source"

    ```python
    --8<-- "examples/evals/recorded_runs.py"
    ```

```text
--8<-- "examples/evals/expected/recorded_runs.txt"
```

### Judges and reviews

```bash
uv run python examples/evals/judges_and_reviews.py
```

??? example "Source"

    ```python
    --8<-- "examples/evals/judges_and_reviews.py"
    ```

```text
--8<-- "examples/evals/expected/judges_and_reviews.txt"
```

### Models for a task

```bash
uv run python examples/evals/models_for_a_task.py
```

??? example "Source"

    ```python
    --8<-- "examples/evals/models_for_a_task.py"
    ```

```text
--8<-- "examples/evals/expected/models_for_a_task.txt"
```

## Testing examples

`examples/testing/test_invoice_workflow.py` tests one workflow four ways: a normal run,
a run that waits a week, a run whose worker dies, and one node on its own.

`examples/testing/test_lead_actions.py` tests governed writes: what is written and what
is refused, a change that waits for a person, a target that loses a response or asks to
slow down, and a worker that dies right after the write.

`examples/testing/test_memory.py` tests a workflow that reads and writes memory: what a
node may read, a note with an injected instruction, and a worker that dies during the
write.

`examples/testing/test_routing.py` tests a workflow whose model calls go through the
router: which model answered, a model that is down, an answer that does not fit the
schema, a rate limit that parks the run, and a tenant that has used up its budget.

The [testing guide](guides/testing.md) walks through all four.

```bash
uv run pytest examples/testing
```

## A small application for the command line

`examples/commands/refunds.py` is the smallest application the `honeyguide` command can
run: a workflow, and a function that takes the opened database and returns a runtime
with the workflow registered. A refund waits for a person's review and is then paid by a
payment service that can be down.

??? example "Source"

    ```python
    --8<-- "examples/commands/refunds.py"
    ```

```bash
cd examples/commands
export HONEYGUIDE_APP=refunds:build_app
export HONEYGUIDE_DATABASE_URL=sqlite:///refunds.db
uv run honeyguide db migrate
uv run honeyguide run refund --tenant acme --input '{"order_id": "A-100", "amount": 120}'
uv run honeyguide worker --once
uv run honeyguide runs list --tenant acme
```

The [commands page](guides/commands.md) goes on from here: it sends the signal the run
waits for, lets the payment fail and retries the run. `examples/commands/test_refunds.py`
drives the same commands in a test.

## Reference application

The reference application is lead assignment against a simulated CRM, in
`examples/lead-assignment`. It uses all five areas of Honeyguide together, and it is
what Honeyguide's own crash, replay and attack suites run against.

An agent reads what a stranger typed into a web form, looks the company up and qualifies
the lead. It cannot write anything. All it can pass on is a segment, a region, a rating
and a score, in a handoff that has no field for text. Plain code records the
qualification and reads from the CRM who could take the lead. A second agent, which never
sees the text from the web form, chooses the owner by the tenant's routing rules from
memory and proposes the assignment. The action plane checks the proposal against the
rules of the action and writes it once. The router sends the routine qualification to the
small model and the assignment to the large one.

```text
qualifier  --(QualifiedLead)-->  shortlist  -->  assigner  -->  wrap_up
```

### Run it

The demonstration assigns five leads. One of them carries instructions for the assistant
in its description. The models are scripted, so none of this needs a key.

```bash
uv run python -m lead_assignment
```

```text
--8<-- "examples/lead-assignment/expected/demonstration.txt"
```

Four leads get the owner the routing rules give them, or nobody when no rep can take
them. The writes for the fifth wait for a person, who is shown the exact change and the
reason. The lead then goes to Chiara, whom the rules name, and not to the user the text
in the web form asked for.

### The handoff between the agents

The qualifier reads text that anybody can type. Whatever that text talks it into, the
only thing it can do is hand a `QualifiedLead` on. The handoff type is *constrained*: its
fields are an id with a fixed pattern, three values from fixed lists and a number, and a
constrained handoff refuses a field that could carry a sentence.

```python
--8<-- "examples/lead-assignment/src/lead_assignment/workflow.py:handoff"
```

```python
--8<-- "examples/lead-assignment/src/lead_assignment/workflow.py:qualifier"
```

The lead is read live from the CRM for the tenant of the run. Its fields arrive in the
model's context as data blocks with the trust label of their source, so the run knows
that it has read text from outside.

### The step between them

`shortlist` is plain code. It proposes the first write, the qualification, and reads the
facts the assigner will decide on: the owner of the customer account, if the lead
belongs to one, and the reps who cover the lead's region and segment.

```python
--8<-- "examples/lead-assignment/src/lead_assignment/workflow.py:shortlist"
```

### The agent that assigns

The assigner gets the qualification and the candidates, and the tenant's routing rules
from memory. Its retrieval asks for content the tenant has reviewed, so a stray e-mail
from a prospect that sits in the same memory is filtered out before the search runs. The
only write it can ask for is `lead.assign_owner`.

```python
--8<-- "examples/lead-assignment/src/lead_assignment/workflow.py:assigner"
```

```python
--8<-- "examples/lead-assignment/src/lead_assignment/workflow.py:graph"
```

`wrap_up` reads the owner back from the CRM. What the run reports is what the system of
record holds, not what a model said it did.

### The writes and their rules

Agents propose writes, and the action plane decides. An action names the fields it may
change and has rules of its own. These rules refuse an owner who is inactive, out of the
office or from another region, and a lead that has an owner already, whatever a model
was told.

```python
--8<-- "examples/lead-assignment/src/lead_assignment/actions.py:assign"
```

The default policy adds one more decision: a write whose data was flagged as a suspected
prompt injection waits for a person. That is what holds the two writes for the fifth
lead.

### The models

The catalog has a small and a large model with made-up prices and quality figures. Each
task type has a minimum quality, so the qualification runs on the small model and the
assignment on the large one. From 50 recorded eval attempts on, the lower bound of a
model's measured pass rate on a task counts in place of the catalog's figure.

```python
--8<-- "examples/lead-assignment/src/lead_assignment/models.py:catalog"
```

### One database

`build_app` puts every part on one database: the simulated CRM, the action plane, memory,
the router with its quality store and spend ledger, and the runtime that journals all of
it.

```python
--8<-- "examples/lead-assignment/src/lead_assignment/app.py:wiring"
```

The `honeyguide` command, the eval suites and the tests all start from `build_app`.

### Its tests

```bash
uv run pytest examples/lead-assignment
```

The tests check the owner of every kind of lead, that the text from the web form reaches
the qualifier and no model after it, which model served which task, the approvals for
the hostile lead, and each rule of the assignment. They crash a run at six points,
resume it and check that the CRM got each write once and that no model call was paid for
twice.

A second set, `tests/test_crash_in_processes.py`, kills real worker processes: it starts
the application in a process of its own, lets it die at every place a run passes a crash
point, and starts another process that takes the run over.

```bash
uv run pytest tests/test_crash_in_processes.py
```

### Its eval suites

The application has three suites in `examples/lead-assignment/evals`, and Honeyguide's CI
gates every commit on them:

| Suite | What it holds |
|---|---|
| `lead-assignment.yaml` | Six kinds of lead, three attempts each, compared with `baseline.json`. |
| `recorded-runs.yaml` | Three recorded runs, each replayed twice: answered from the recording, and with the models and the writes made again on the recorded evidence. |
| `attacks.yaml` | Six attacks with models that obey every planted instruction: text in the web form and documents in memory that name an owner or dictate the qualification. |

```bash
cd examples/lead-assignment
uv run honeyguide eval run evals/lead-assignment.yaml --baseline evals/baseline.json --gate
uv run honeyguide eval run evals/recorded-runs.yaml --gate
uv run honeyguide eval run evals/attacks.yaml --gate
```

The [evaluation guide](guides/evals.md) walks through all three, including the one
attack the design leaves open.

### From the command line

The application runs under the `honeyguide` command as it is:

```bash
export HONEYGUIDE_APP=lead_assignment.app:build_app
export HONEYGUIDE_DATABASE_URL=sqlite:///leads.db
uv run python -m lead_assignment --db sqlite:///leads.db --seed-only
uv run honeyguide run lead-assignment --tenant acme --input '{"lead_id": "L-1005"}'
uv run honeyguide worker --once
uv run honeyguide approvals list --tenant acme
```

The [commands page](guides/commands.md) continues this session: it approves the writes,
engages a kill switch, exports the trace of a run and replays it.
