# Examples

Every example on this page is a file in the repository that you can run. Their output is
recorded next to them and checked by the test suite on every commit, so what you see here
is what the code prints.

To run them, [install Honeyguide from the repository](getting-started.md#install) and
run the commands from the repository root. None of them needs a database server or an
API key: they use SQLite, a scripted model where a model is involved, and the simulated
CRM where a system of record is involved.

- [Quickstart examples](#quickstart-examples): workflows, agents, crashes, waiting and
  replay.
- [Write-back examples](#write-back-examples): changing records in another system
  through the action plane.
- [Testing examples](#testing-examples): tests for a workflow and for governed writes.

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

## Testing examples

`examples/testing/test_invoice_workflow.py` tests one workflow four ways: a normal run,
a run that waits a week, a run whose worker dies, and one node on its own.

`examples/testing/test_lead_actions.py` tests governed writes: what is written and what
is refused, a change that waits for a person, a target that loses a response or asks to
slow down, and a worker that dies right after the write.

The [testing guide](guides/testing.md) walks through both.

```bash
uv run pytest examples/testing
```

## Reference application

The reference application is lead assignment against a simulated CRM: an agent qualifies
an inbound lead, a second agent proposes its owner, and the change is written to the CRM
through governed write-back. It uses all five areas of Honeyguide together.

It is not in the repository yet. It follows the packages it depends on, and its
walkthrough will be added to this page when it lands. The [status page](status.md) shows
where each package stands.
