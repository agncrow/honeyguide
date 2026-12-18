# Memory examples

Run the commands from the repository root after
[installing Honeyguide](../getting-started/installation.md#install). None of them needs a
database server or an API key.

These scripts store and retrieve memory. The [memory guide](../guides/memory.md) explains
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

## A first retrieval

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

## Access control and authorization { #who-can-read-what }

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

## Live facts and playbooks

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

## Governed memory writes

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

## Untrusted context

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

## An agent with memory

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

## Precomputed summaries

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

## Episodes and erasure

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
