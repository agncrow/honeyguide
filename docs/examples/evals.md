# Evaluation examples

Run the commands from the repository root after
[installing Honeyguide](../getting-started/installation.md#install). None of them needs a
database server or an API key.

These scripts run eval suites. The systems under test and the judges in them are
scripted, so the scripts decide what is answered. The
[evaluation guide](../guides/evals.md) explains each behaviour they show.

| Example | What it shows |
|---|---|
| [`first_suite.py`](#a-first-suite) | A suite of cases run five times each against a function, pass rates with intervals, and a result saved to a file. |
| [`evaluate_an_agent.py`](#evaluate-an-agent) | An agent with a tool, ten attempts per case, the attempts that failed, and a gate that refuses a worse model. |
| [`scores_and_rubric.py`](#scores-and-the-rubric) | Checks of your own, weights, a hard check, and how the scores of an attempt become a verdict. |
| [`baseline_and_gate.py`](#a-baseline-and-a-gate) | A baseline, a later result compared with it case by case, and a gate with and without minimum pass rates. |
| [`recorded_runs.py`](#recorded-runs-as-cases) | The trace of a run as three eval cases, and a change to a model that one of them catches. |
| [`judges_and_reviews.py`](#judges-and-reviews) | A model as a judge, a review queue for people, and how often the judge agrees with them. |
| [`models_for_a_task.py`](#models-for-a-task) | One suite run against two models, and the router choosing the cheaper one once it has been measured. |

## A first suite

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

## Evaluate an agent

```bash
uv run python examples/evals/evaluate_an_agent.py
```

??? example "Source"

    ```python
    --8<-- "examples/evals/evaluate_an_agent.py"
    ```

```text
--8<-- "examples/evals/expected/evaluate_an_agent.txt"
```

The [evaluation tutorial](../tutorials/evaluation.md) builds this suite step by step.

## Scores and the rubric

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

## A baseline and a gate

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

## Recorded runs as cases

The run that is recorded is a run of the [reference application](lead-assignment.md).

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

## Judges and reviews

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

## Models for a task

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
