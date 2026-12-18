# Evaluate an agent

**Goal:** run an agent on a suite of cases, ten times each, and let a gate decide whether
the result is good enough.
**Target time:** 10 minutes.
**You need:** [First agent](../getting-started/first-agent.md). The model is scripted.

An agent does not pass or fail a case. It passes it some share of the time, and a change
to a prompt, a model or a tool moves that share. So every case is attempted several
times, and the result is a pass rate with a confidence interval.

## The agent

The agent sorts support tickets, like the one in [First agent](../getting-started/first-agent.md).
It is defined again in `examples/evals/evaluate_an_agent.py`, so that the file runs on
its own. Its model is scripted to stand in for a real one: it looks the order up when a
ticket names one, and it gets the category wrong now and then, as a real model does.

## The target

A suite runs a *target*. For a workflow, the target has a `build` function that sets the
application up for one attempt. Every attempt gets an empty database of its own, so no
attempt sees what another one wrote.

```python title="examples/evals/evaluate_an_agent.py"
--8<-- "examples/evals/evaluate_an_agent.py:target"
```

`env.random()` is seeded for the attempt, so the stand-in model is wrong in the same
attempts every time the suite runs. A real application passes its router instead.

## The suite

A case is an input and the checks that say what a good answer looks like. Checks under
`checks` apply to every case.

```python
--8<-- "examples/evals/evaluate_an_agent.py:suite"
```

The checks read the run: its status, the final state under `output`, the tools that were
called and the number of model calls. None of them needs a model.

## Run it

```python
--8<-- "examples/evals/evaluate_an_agent.py:run"
```

```bash
uv run python examples/evals/evaluate_an_agent.py
```

```text
--8<-- "examples/evals/expected/evaluate_an_agent.txt"
```

## What happened

28 of 30 attempts passed. The interval says what the pass rate could be with that much
evidence: ten attempts of one case leave a wide one. The gate asked for at least 80%
overall, and passed.

The failed attempts say which check failed and why. Here the model called a shipping
question `billing` twice.

The last part runs the same suite with a model that is wrong far more often. The gate
refuses that result, with the reason. In CI, a refused gate is what stops the change.

## Next

- [Evaluation](../guides/evals.md) covers suite files in YAML and `honeyguide eval run`,
  baselines and a gate that compares with one, recorded runs as cases, judges, reviews by
  people, and suites under attack.
- [Debugging and tracing](../guides/debugging.md) shows the pages for a result, a run and
  the difference between two runs.
- [Deployment](../deployment/index.md): run workers against Postgres, the last step of the
  [learning path](index.md#a-learning-path).
