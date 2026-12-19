<p align="center"><img src="https://raw.githubusercontent.com/agncrow/honeyguide/main/assets/honeyguide.svg" width="96" alt="Honeyguide"></p>

# honeyguide-evals

Measure what an agent does, and stop a change that makes it worse.

- **Cases in Python or in a file**: an input and the checks that say what a good run
  looks like, in a YAML or JSON suite that sits next to the code.
- **Checks on the answer and on the way there**: the output, the final state, which
  tools were called, which writes went through, what was read, cost, tokens and time.
  Hard checks fail an attempt whatever the other checks say.
- **Any target**: a Honeyguide workflow, one model behind a gateway, or a function from
  another framework.
- **Repeated runs with statistics**: every case is attempted several times. Pass rates
  come with a confidence interval, and a comparison with a baseline says which cases got
  worse by more than chance.
- **A gate for CI**: a command that ends with a non-zero exit code when a change may not
  go on, and says why.
- **Traces as cases**: a recorded run becomes a case that is replayed against its
  recording, with the models asked again or not.
- **Judges and people**: an LLM judge that is calibrated against human decisions, and a
  review queue for the answers only a person can grade.
- **Attacks**: planted instructions in documents, in memory and in tool results, edits
  by somebody else during a run, and a model that falls for everything.
- **Pages to look at**: a report of a suite, one run with every call, and two runs side
  by side, as HTML files without scripts.
- **Quality for routing**: measured pass rates per model and task type go to the store
  the router reads.

## Install

```bash
pip install honeyguide-evals
```

The `honeyguide eval` command comes with [`honeyguide`](https://pypi.org/project/honeyguide/),
which brings every Honeyguide package.

## A quick look

A suite of one case that is attempted ten times, and a gate against the accepted
baseline:

```python
from honeyguide.evals import Baseline, EvalCase, Suite, gate, run_suite
from honeyguide.evals.checks import max_cost_usd, no_write, output, status

suite = Suite(
    "support-desk",
    runs=10,
    cases=[
        EvalCase(
            id="double-charge",
            input={"text": "I was charged twice."},
            expect=[
                status("completed"),
                output("kind", equals="billing"),
                no_write("crm.delete_record"),
                max_cost_usd(0.02),
            ],
        ),
    ],
)

result = await run_suite(suite, answer)  # a workflow, one model, or any function
print(result.summary())

decision = gate(result, Baseline.load("baseline.json"))
print(decision.passed, decision.reasons)
```

The same from a shell, with the `honeyguide` package installed:

```console
honeyguide eval run suite.yaml --baseline baseline.json --gate --report report.html
```

The [evaluation examples](https://agncrow.github.io/honeyguide/examples/evals/) cover
rubrics, judges, reviews, recorded runs and the report pages.

## Learn more

- [Evaluation](https://agncrow.github.io/honeyguide/guides/evals/)
- [Tutorial: evaluate an agent](https://agncrow.github.io/honeyguide/tutorials/evaluation/)
- [Debugging and tracing](https://agncrow.github.io/honeyguide/guides/debugging/)
- [Examples: suites, baselines, judges, recorded runs](https://agncrow.github.io/honeyguide/examples/evals/)
- [API reference](https://agncrow.github.io/honeyguide/reference/evals/)

## Part of Honeyguide

Honeyguide is an open-source Python framework for reliable AI agents: durable workflows,
safe actions, memory, evaluation and model routing, on one runtime and one execution
journal. It is an early release, and the
[status page](https://agncrow.github.io/honeyguide/status/) says what is available and
the known limits.

| Package | What it holds |
|---|---|
| [`honeyguide`](https://pypi.org/project/honeyguide/) | All of the packages below, and the `honeyguide` command |
| [`honeyguide-core`](https://pypi.org/project/honeyguide-core/) | Graphs, state, agents, tools, steps and the journal's records |
| [`honeyguide-runtime`](https://pypi.org/project/honeyguide-runtime/) | Durable execution, workers, schedules, traces and replay |
| [`honeyguide-actions`](https://pypi.org/project/honeyguide-actions/) | Safe actions: governed writes to systems of record |
| [`honeyguide-context`](https://pypi.org/project/honeyguide-context/) | Memory and retrieval |
| [`honeyguide-routing`](https://pypi.org/project/honeyguide-routing/) | The model router and the provider adapters |
| [`honeyguide-evals`](https://pypi.org/project/honeyguide-evals/) | Eval suites, gates and the pages that show traces |

## Licence

Licensed under either of the MIT licence
([LICENSE-MIT](https://github.com/agncrow/honeyguide/blob/main/LICENSE-MIT)) or the Apache
licence, version 2.0
([LICENSE-APACHE](https://github.com/agncrow/honeyguide/blob/main/LICENSE-APACHE)), at your
option.
