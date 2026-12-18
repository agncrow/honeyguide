# Quickstart examples

Run the commands from the repository root after
[installing Honeyguide](../getting-started/installation.md#install). None of them needs a
database server or an API key.

| Example | What it shows |
|---|---|
| [`first_workflow.py`](#a-first-workflow) | State, steps, nodes, a graph and the journal. |
| [`first_agent.py`](#a-first-agent) | The smallest agent: instructions, a typed answer and a scripted model. |
| [`crash_and_resume.py`](#crash-and-resume) | A worker process is killed and another one finishes the run. |
| [`wait_for_a_person.py`](#wait-for-a-person) | A run parks until a person answers, then routes on the answer. |
| [`parallel_branches.py`](#parallel-branches) | Parallel branches, fan-out over a list, and a join. |
| [`agent_with_tools.py`](#an-agent-with-tools) | An agent with a tool, a typed answer and a budget. |
| [`two_agents.py`](#two-agents) | Two agents and a typed handoff between them. |
| [`replay_a_run.py`](#replay-a-run) | Replaying a recorded run, and forking it. |

## A first workflow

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

## A first agent

```bash
uv run python examples/quickstart/first_agent.py
```

??? example "Source"

    ```python
    --8<-- "examples/quickstart/first_agent.py"
    ```

```text
--8<-- "examples/quickstart/expected/first_agent.txt"
```

[First agent](../getting-started/first-agent.md) explains it line by line, and adds
tools and a budget.

## Crash and resume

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

## Wait for a person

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

## Parallel branches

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

## An agent with tools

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

## Two agents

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

## Replay a run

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
