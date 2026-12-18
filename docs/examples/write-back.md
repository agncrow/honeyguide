# Safe action examples

Run the commands from the repository root after
[installing Honeyguide](../getting-started/installation.md#install). None of them needs a
database server or an API key.

These scripts change records in the simulated CRM through the action plane. The
[safe actions guide](../guides/write-back.md) explains each behaviour they show.

| Example | What it shows |
|---|---|
| [`first_action.py`](#a-first-governed-write) | Declaring an action, proposing it from a node, and reading the ledger. |
| [`approve_a_change.py`](#approve-a-change) | A person approves one exact change, and is asked again when the record changes. |
| [`untrusted_text.py`](#untrusted-text) | An agent is told what to do by text in a record, and policy sends the change to a person. |
| [`constrained_values.py`](#constrained-values) | Untrusted external text informs a change without steering it: a quarantine block, and a handoff with no room for text. |
| [`outside_a_workflow.py`](#outside-a-workflow) | The action plane without the runtime: idempotency keys, policy rules, shadow mode and guards. |
| [`when_the_target_misbehaves.py`](#when-the-target-misbehaves) | Failures of the target system: lost responses, rate limits, outages, an outcome nobody can know, and undoing a write. |
| [`crash_during_a_write.py`](#a-crash-during-a-write) | A worker process is killed on both sides of a write, and the record is changed once. |

## A first governed write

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

## Approve a change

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

## Untrusted text

The model in this example is scripted to follow an instruction that someone outside the
company typed into a lead's description. The agent's code has no defence against that. The change is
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

## Constrained values

The same description and the same scripted model as above. This time the text is read
in a quarantine block, or by an agent that can only pass on a segment and a number, so
the code that chooses the owner never has it. The last part shows the same two agents
with a handoff that has a text field: the instruction travels along, and policy asks a
person. [When text should inform a change](../guides/write-back.md#constrained-values) and
[constrained handoffs](../guides/agents.md#constrained-handoffs) explain both ways.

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

## Outside a workflow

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

## When the target system fails { #when-the-target-misbehaves }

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

## A crash during a write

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
