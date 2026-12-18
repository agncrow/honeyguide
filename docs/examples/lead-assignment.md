# The reference application

The reference application is lead assignment against a simulated CRM, in
`examples/lead-assignment`. It uses all five areas of Honeyguide together, and it is
what Honeyguide's own crash, replay and attack suites run against.

An agent reads untrusted text that someone typed into a web form, looks the company up
and qualifies the lead. It cannot write anything. All it can pass on is a segment, a region, a rating
and a score, in a handoff that has no field for text. Plain code records the
qualification and reads from the CRM who could take the lead. A second agent, which never
sees the text from the web form, chooses the owner by the tenant's routing rules from
memory and proposes the assignment. The action plane checks the proposal against the
rules of the action and writes it once. The router sends the routine qualification to the
small model and the assignment to the large one.

```text
qualifier  --(QualifiedLead)-->  shortlist  -->  assigner  -->  wrap_up
```

## Run it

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

## The handoff between the agents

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

## The step between them

`shortlist` is plain code. It proposes the first write, the qualification, and reads the
facts the assigner will decide on: the owner of the customer account, if the lead
belongs to one, and the reps who cover the lead's region and segment.

```python
--8<-- "examples/lead-assignment/src/lead_assignment/workflow.py:shortlist"
```

## The agent that assigns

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

## The writes and their rules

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

## The models

The catalog has a small and a large model with made-up prices and quality figures. Each
task type has a minimum quality, so the qualification runs on the small model and the
assignment on the large one. From 50 recorded eval attempts on, the lower bound of a
model's measured pass rate on a task counts in place of the catalog's figure.

```python
--8<-- "examples/lead-assignment/src/lead_assignment/models.py:catalog"
```

## One database

`build_app` puts every part on one database: the simulated CRM, the action plane, memory,
the router with its quality store and spend ledger, and the runtime that journals all of
it.

```python
--8<-- "examples/lead-assignment/src/lead_assignment/app.py:wiring"
```

The `honeyguide` command, the eval suites and the tests all start from `build_app`.

## Its tests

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

## Its eval suites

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

The [evaluation guide](../guides/evals.md) walks through all three, including the one
attack the design leaves open.

## From the command line

The application runs under the `honeyguide` command as it is:

```bash
export HONEYGUIDE_APP=lead_assignment.app:build_app
export HONEYGUIDE_DATABASE_URL=sqlite:///leads.db
uv run python -m lead_assignment --db sqlite:///leads.db --seed-only
uv run honeyguide run lead-assignment --tenant acme --input '{"lead_id": "L-1005"}'
uv run honeyguide worker --once
uv run honeyguide approvals list --tenant acme
```

The [commands page](../guides/commands.md) continues this session: it approves the writes,
engages a kill switch, exports the trace of a run and replays it.
