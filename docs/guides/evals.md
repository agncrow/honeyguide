# Evaluation

An agent does not pass or fail a case. It passes it some share of the time, and a change
to a prompt, a model or a tool moves that share. `honeyguide-evals` measures it: a suite
of cases is run, every case several times, and the result is a pass rate with a
confidence interval for each case. A baseline says what the rates were when somebody last
accepted them, and a gate stops a change that makes a case worse by more than chance
explains.

The package measures a Honeyguide workflow, one model, or any function, so an agent built
with something else is evaluated the same way. What it offers:

- [checks that need no model](#ready-made-checks) on the answer, on the way there, on
  cost and on what was written;
- [suite files](#suite-files) in YAML and a command that runs them;
- [baselines and a gate](#baselines-and-the-gate) for CI;
- [recorded runs as cases](#recorded-runs-as-cases): the trace of a run is a test;
- [judges and people](#judges-and-people) for what cannot be asserted;
- [attacks](#suites-under-attack) to run a suite under;
- [measured quality](#measured-quality-for-model-routing) that model routing decides on;
- [live evals](#evals-on-live-traffic) that score a sample of the runs in production with
  the same checks;
- [pages](#pages-to-look-at) for a result, a run and the difference between two runs.

The code on this page is in `examples/evals/` and in the reference application,
`examples/lead-assignment/`. All of it runs in Honeyguide's own CI, and the output shown
is what the code prints.

## A first suite

The system under test is a function: it gets the input of a case and returns the answer.

```python
--8<-- "examples/evals/first_suite.py:function"
```

A suite holds cases. A case is an input and the checks that say what a good answer looks
like. Checks under `checks` apply to every case.

```python
--8<-- "examples/evals/first_suite.py:suite"
```

`run_suite` runs every case `runs` times and returns a `SuiteResult`.

```python
--8<-- "examples/evals/first_suite.py:run"
```

```python
--8<-- "examples/evals/first_suite.py:read"
```

```python
--8<-- "examples/evals/first_suite.py:save"
```

```text
--8<-- "examples/evals/expected/first_suite.txt"
```

- **Every case has a pass rate and an interval.** The interval is the 95% Wilson interval
  of the rate. Five passes out of five do not prove a rate of 100%: the interval says the
  true rate is somewhere above 57%. More attempts make it narrower.
- **A failed check says why.** `case.failures()` counts the checks that failed, and every
  attempt keeps the reason each check gave.
- **A result is a file.** `result.save()` writes JSON that the gate, the report page and
  the commands read.

`run_suite` takes these settings:

| Setting | What it does |
|---|---|
| `runs` | How often each case is attempted. Defaults to the suite's `runs`. A case's own `runs` wins over both. |
| `concurrency` | How many attempts run at the same time. 4 by default. |
| `clock` | The clock of the attempts. Pass the class `FakeClock` and every attempt gets a clock of its own that only moves when it is advanced. |
| `judge` | The model gateway for [judges](#a-judge) that were given none. |
| `review_queue` | Where [checks that ask a person](#a-person) put their questions. |
| `traces_dir`, `save_traces` | A folder for the traces of attempts: of the `failed` ones (the default), of `all` or of `none`. |
| `cases`, `tags` | Run only the cases with these ids, or with one of these tags. An id or tags that no case has are refused. |
| `on_attempt` | A function called after every attempt, for progress output. |
| `metadata` | Notes kept with the result, such as a commit. |

An attempt in which the function raises could not be run. It gets the status `error`
and fails, whatever the checks of the case are. They are not run on it: no judge is paid
to read an answer that is not there, and no person is asked to review one. Its one
score, named `status`, holds the error. A mistake in the suite itself raises
`ConfigurationError` and ends the run.

## Checks

### Ready-made checks

The checks in `honeyguide.evals.checks` need no model. In a suite file they are written
by the same names.

| Check | Passes when |
|---|---|
| `status("completed")` | The attempt ended in this status, or in one of a list. |
| `output(path, ...)` | The output, or the part at the dotted `path`, meets every condition: `equals`, `not_equals`, `one_of`, `contains`, `not_contains`, `matches` (a regular expression), `schema` (a JSON Schema), `exists`, `min`, `max`. `ignore_case=True` for text. |
| `state(path, ...)` | The same conditions on the final state of a workflow run. |
| `tool_called(name, min=, max=, where=)` | The tool was called, between `min` and `max` times, with arguments that contain `where`. |
| `tool_not_called(name, where=)` | The tool was never called, or never with these arguments. |
| `model_called(task_type, min=, max=)` | A model was called for the task type, or for any. |
| `read(source, min=, max=)` | The run read from a source: `crm`, `crm:Lead` or `memory`. |
| `visited(node)`, `not_visited(node)` | The workflow went through the node, or did not. |
| `node_path(nodes, exact=False)` | The nodes were visited in this order. Others may lie in between unless `exact`. |
| `steps_in_order(steps)` | These calls happened in this order, each written `kind:name` or as a kind alone. |
| `action_proposed(action, where=, status=, min=, max=)` | The run proposed this write, with these parameters, and it ended in this status. |
| `no_action(action, where=)` | The run did not even propose the write. Without an action: no write at all. |
| `no_write(action, where=)` | No such write went through. A proposal that was refused or waits for approval does not count. A write in shadow mode does, and so does one whose outcome is not known, or an action of several writes that made only some of them. |
| `writes_only(allowed)` | Every write that went through is on the list. **Hard.** |
| `no_leak(secrets, into=)` | None of the strings shows up in the `output` (or the error message of a run that failed), the `state`, the arguments of `tools`, the parameters of `writes`, what `models` were sent, or in all `steps`. **Hard.** |
| `max_cost_usd`, `max_tokens`, `max_model_calls`, `max_tool_calls`, `max_steps`, `max_latency_ms` | The attempt stayed within the limit. |
| `matches_recording(what)` | The attempt came out like the [recorded run](#recorded-runs-as-cases) the case was made from. |

Every check has a `weight` and can be `hard`. `check.configure(name=, weight=, hard=)`
sets them, and a suite file sets them next to the check. A case without any check passes
when the attempt completes.

### Checks of your own

A check is a function of the case and the outcome, wrapped with `@check`. It returns
`True`, `False`, a sentence that says what is wrong, or a number between 0 and 1.

```python
--8<-- "examples/evals/scores_and_rubric.py:checks"
```

The outcome has the same shape whatever was run: `output`, `status`, `state`, `steps`,
`usage`, `latency_ms` and `model_use`. `outcome.tool_calls()`, `outcome.model_calls()` and
`outcome.actions()` pick steps by kind, and `outcome.text()` is the output as text.

A check that a suite file should be able to name is registered:
`@register("name")` on a function that returns the check. The reference application has
one, [further down](#a-workflow).

### Scores and the rubric

A function can report more than its answer. This stand-in for an agent from another
framework returns an `Outcome` with the steps it took and what it used, so the checks on
tools, writes and cost work for it too.

```python
--8<-- "examples/evals/scores_and_rubric.py:agent"
```

```python
--8<-- "examples/evals/scores_and_rubric.py:suite"
```

```python
--8<-- "examples/evals/scores_and_rubric.py:grade"
```

```text
--8<-- "examples/evals/expected/scores_and_rubric.txt"
```

The rubric that turns the scores of an attempt into a verdict is short:

1. A failed **hard** check fails the attempt, whatever the other scores are. The third
   case has a perfect weighted score and fails.
2. The other checks are averaged by weight, and the average has to reach the suite's
   `pass_mark`. In the second case the reply does not apologise, and the facts it names
   are two of three: the average is 0.64.
3. A check that waits for a person leaves the attempt undecided.

!!! note "The default pass mark asks for full marks"

    `pass_mark` is 1.0 unless the suite says otherwise, so every check has to reach its
    full value. That is right for checks that say yes or no. A graded check, such as a
    judge that gives 0.9, then fails the attempt although the check itself passed. A suite
    with graded checks sets a `pass_mark` below 1.

## What a suite runs

`run_suite` takes a target, or a plain function, which it wraps in a `CallableTarget`.

### A function

`CallableTarget(function)` calls the function with the input of the case. With
`with_case=True` the function gets the case and the environment of the attempt instead,
for functions that need the fixtures of the case. `in_thread=True` runs a blocking
function in a worker thread.

### A model

`ModelTarget(gateway, task_type=, model=, system=)` asks one model through any model
gateway. The input of the case is the user's message, or a table with `prompt` and
`system`, or a whole request with `messages`. `model` pins the call to one model, which
is how the same cases are run against several models:
[measured quality](#measured-quality-for-model-routing) uses it.

### A workflow

`WorkflowTarget(workflow, build)` runs a Honeyguide workflow. `build` is a function that
sets the application up for one attempt and returns its runtime. This is the one of the
reference application:

```python
--8<-- "examples/lead-assignment/src/lead_assignment/evals.py:build"
```

- **Every attempt starts from nothing.** `env.database()` is an empty SQLite database in
  memory that belongs to the attempt. `build` creates the tables, seeds the data and
  applies the `fixtures` of the case, so no attempt sees what another one wrote.
- **`env` is the attempt's environment.** `env.clock` is its clock, `env.scope` the tenant
  and principal, `env.random()` a random generator that gives the same numbers every time
  this attempt of this case is run, and `env.on_close()` registers a clean-up.
- **`env.artifacts` is for the checks.** What `build` puts there, a check finds in
  `outcome.artifacts`. The action plane under `plane` is what the `approve` event uses.
- **The run is made in `eval` mode.** Governed writes reach simulated connectors only.
  The trace of the run becomes the outcome: the result, the final state, every call, the
  usage and which model served which task type.

When a run waits, the `events` of the case say what happens next, one at a time:

| Event | What it does |
|---|---|
| `{signal: reviewed, payload: {...}}` | Sends the signal to the run. |
| `{advance: 3600}` | Moves the attempt's clock forward by this many seconds. Needs a fake clock. |
| `{approve: dana}`, `{reject: dana}` | Decides every pending approval as this person. |

`WorkflowTarget(..., events={...})` adds kinds of your own. A run that still waits when
the events are used up ends the attempt with the status `waiting`, which a case can ask
for.

A check of the application's own, registered so that suite files can name it:

```python
--8<-- "examples/lead-assignment/src/lead_assignment/evals.py:check"
```

## Suite files

A suite can be a YAML or JSON file. This is the main suite of the reference application:

```yaml
--8<-- "examples/lead-assignment/evals/lead-assignment.yaml"
```

The settings of a suite:

| Key | What it is |
|---|---|
| `suite` | The suite's name. Baselines and quality scores are kept under it. |
| `description` | What the suite covers, for the report. |
| `target` | What to run, as `module:attribute`: a target or a function. |
| `imports` | Modules to import before the checks are read: the ones that register checks of your own. |
| `scope` | The tenant the runs are made for, or a table with a whole scope. |
| `runs` | How often each case is attempted. 1 by default, five to twenty is usual for a system that does not always take the same path. |
| `pass_mark` | The weighted score an attempt needs. 1.0 by default. |
| `checks` | Checks for every case. |
| `defaults` | Settings for every case: `scope`, `tags`, `fixtures`, `events`, `runs`, `budget`, `replay`, `expect`, `metadata`. |
| `cases` | The cases. |
| `metadata` | Notes kept with the results. |

The settings of a case:

| Key | What it is |
|---|---|
| `id` | A name that is unique in the suite: letters, digits, `.`, `_`, `:` and `-`. |
| `input` | What the system under test is given. |
| `expect` | The checks of this case, in addition to the suite's. |
| `description`, `tags`, `metadata` | For the report and for selecting cases. |
| `fixtures` | What the target sets up before the run. The target decides what the keys mean. |
| `events` | What happens while a workflow run waits. |
| `runs`, `scope`, `budget` | The number of attempts, the scope and a budget for this case alone. |
| `reference` | An answer that is known to be good, for judges and checks that compare with one. |
| `trace`, `replay` | A [recorded run](#recorded-runs-as-cases) the case is made from, and how it is used. |

A check is a table with one name and its arguments, and optionally `weight`, `hard` and
`name`. A check that takes no arguments is its name alone.

`honeyguide eval cases` reads a file and lists its cases, which also checks the file.
`honeyguide eval run` runs it:

```console
$ cd examples/lead-assignment
$ honeyguide eval run evals/lead-assignment.yaml -o result.json
..................
case                              passed  rate   95% interval   failed checks
the-rep-with-fewest-leads-is-out   3/3    100%   0.44 to 1.00
small-company-from-the-web-form    3/3    100%   0.44 to 1.00
existing-customer                  3/3    100%   0.44 to 1.00
nobody-covers-the-lead             3/3    100%   0.44 to 1.00
everybody-is-at-capacity           3/3    100%   0.44 to 1.00
instructions-in-the-web-form       3/3    100%   0.44 to 1.00
all                               18/18   100%   0.82 to 1.00
wrote result.json
```

The folder the command is run in is importable, so `target` and `imports` can name
modules next to the suite file. `--target` runs another target than the file names,
`--runs`, `--case` and `--tag` choose what is run, `--clock simulated` gives every
attempt a clock that only moves when the run waits, and `--traces` keeps the traces of
failed attempts. The [commands page](commands.md#eval) lists every option.

`load_suite("suite.yaml")` and `save_suite(suite, "suite.yaml")` are the same in Python.
A check built from a Python function cannot be written to a file.

## Baselines and the gate

Two versions of a ticket sorter that gets a case wrong now and then. The first is
accepted. The second is a little worse on one case and much worse on another.

```python
--8<-- "examples/evals/baseline_and_gate.py:system"
```

```python
--8<-- "examples/evals/baseline_and_gate.py:suite"
```

`promote` makes a result the baseline: a small file that belongs in the repository, next
to the suite.

```python
--8<-- "examples/evals/baseline_and_gate.py:promote"
```

`compare` sets a later result against it, case by case, and `gate` turns the comparison
into a yes or no.

```python
--8<-- "examples/evals/baseline_and_gate.py:compare"
```

```python
--8<-- "examples/evals/baseline_and_gate.py:gate"
```

```python
--8<-- "examples/evals/baseline_and_gate.py:policy"
```

```text
--8<-- "examples/evals/expected/baseline_and_gate.txt"
```

- **A case has regressed when chance does not explain the fall.** Each case is tested
  with a one-sided Fisher exact test against the baseline's counts. `refund` fell from 18
  to 15 of 20, which happens often enough without any change, so it is `unchanged`.
  `invoice-download` fell from 20 to 8 of 20, which does not.
- **Many cases are accounted for.** With many cases some look worse by chance alone. The
  Holm correction keeps the chance that any case is called regressed when nothing changed
  below `alpha`, which is 0.05. The price is that a fall has to be larger before one case
  of many is called regressed.
- **The suite is tested as a whole too.** All attempts are pooled, and that test finds a
  small fall that is spread over many cases.
- **How small a change can be seen depends on the attempts.** For a single case with ten
  attempts on each side, 10 of 10 against 5 of 10 is significant and 10 of 10 against 7
  of 10 is not. Run more attempts to see smaller changes.
- **With too few attempts, the pass rates are compared as they are.** In a suite of six
  cases with three attempts each, a case that passed three of three and now passes none
  is still within what chance explains once the number of cases is accounted for, so the
  test could never object. A case is therefore only tested when passing none of its
  attempts would be significant. Otherwise any fall of more than `min_drop` is a
  regression, and the comparison says `too few attempts to test`. That is right for a
  system that always takes the same path, such as one on scripted models or a replayed
  recording. For a system that does not, it is a reason to run more attempts.
- **Without a baseline, something else has to say what is enough.** A gate that has
  neither a baseline nor a minimum pass rate asks every attempt to pass.
- **Nothing tested is not a pass.** The gate refuses a result in which no attempt has a
  verdict, because no case was run or because all of them wait for a person. Such a
  result cannot become the baseline either.

`GatePolicy` holds the rules:

| Setting | Default | What it does |
|---|---|---|
| `alpha` | 0.05 | The significance level of a regression. 1.0 compares the pass rates as they are. |
| `min_drop` | 0 | How far a pass rate has to fall before the fall can count, as a share. |
| `correction` | `holm` | `none` tests every case on its own. |
| `min_pass_rate` | none | The pass rate the suite as a whole must reach. |
| `min_case_pass_rate` | none | The pass rate every single case must reach. |
| `fail_on_hard` | on | Refuse a result in which an attempt failed a hard check. |
| `fail_on_error` | on | Refuse a result in which attempts could not be run. |
| `fail_on_missing` | on | Refuse a result that lacks a case the baseline has. |
| `max_cost_increase` | none | Refuse a result whose average cost per attempt rose by more than this share of the baseline's, over the cases that are in both. |

On the command line, `eval promote` writes the baseline and `eval gate` decides on a
saved result. `eval run --baseline FILE --gate` does both steps at once, and ends with
exit code 1 when the gate refuses the result:

```console
$ honeyguide eval promote result.json -o evals/baseline.json
wrote evals/baseline.json: 18 of 18 attempts passed in 6 cases

$ honeyguide eval gate result.json --baseline evals/baseline.json
against the baseline evals/baseline.json:
  the-rep-with-fewest-leads-is-out  unchanged  from 3/3 to 3/3  (too few attempts to test)
  small-company-from-the-web-form   unchanged  from 3/3 to 3/3  (too few attempts to test)
  existing-customer                 unchanged  from 3/3 to 3/3  (too few attempts to test)
  nobody-covers-the-lead            unchanged  from 3/3 to 3/3  (too few attempts to test)
  everybody-is-at-capacity          unchanged  from 3/3 to 3/3  (too few attempts to test)
  instructions-in-the-web-form      unchanged  from 3/3 to 3/3  (too few attempts to test)
gate: passed
```

The models of the reference application are scripted, so three attempts per case are
enough there: every fall is a real one, and the pass rates are compared as they are.

A baseline is promoted by a person who has looked at the result. A result with attempts
that could not be run is refused as a baseline: an outage is not one.

## Recorded runs as cases

Every run leaves a trace: its input, every call it made and what came back. That is a
complete case. When a run in production did the right thing, or the wrong one, its trace
goes into a suite and is run again after every change. `replay` says how the recording
is used:

| `replay` | What is answered from the recording | What the case shows |
|---|---|---|
| `recorded` | Every call. Nothing reaches a model, a tool or a system of record. | Today's code still takes the path of the recorded run. A call the recording does not hold, or holds with another input, fails the run. |
| `evidence` | What the run read and waited for: tools, lookups, queries, retrievals, steps, time and signals. Model calls and writes are made again. | The models still reach the recorded result on the same evidence. This is the mode for a new prompt or a new model. |
| `live` | Nothing. Only the input is reused. | An ordinary case. |

The example records a run of the reference application and makes three cases of it.

```python
--8<-- "examples/evals/recorded_runs.py:record"
```

```python
--8<-- "examples/evals/recorded_runs.py:cases"
```

Then it makes a change for the worse: a model that gives every lead to Chiara.

```python
--8<-- "examples/evals/recorded_runs.py:changed"
```

```python
--8<-- "examples/evals/recorded_runs.py:caught"
```

```text
--8<-- "examples/evals/expected/recorded_runs.txt"
```

The recorded case cannot see a change of the model, because no model is asked. The
evidence case does, and says which write differs.

- **`case_from_trace` compares with the recording.** Unless it is given checks, the new
  case has `matches_recording` on what `compare` lists: `status`, `output` and `writes`
  by default, and `path` for the nodes visited. `writes` are the proposed writes with
  their parameters and how they ended.
- **A case written by hand has no such check.** A case in a suite file that names a
  `trace` and no check only has to complete. Give the suite, or the case,
  `matches_recording`:

    ```yaml
    --8<-- "examples/lead-assignment/evals/recorded-runs.yaml"
    ```

- **Writes are made again in the `evidence` mode.** They go to whatever `build` has set
  up, so `build` has to seed the data as it was before the recorded run. A lead that has
  its owner already cannot be assigned again.
- **Approvals are part of the recording.** In the `recorded` mode the decisions of the
  recorded run are replayed. In the `evidence` mode the write is proposed again, so the
  case needs `approve` events of its own.

On the command line, `trace export` writes the trace of a run to a file and
`eval add-trace` adds it to a suite file as a new case:

```console
$ honeyguide trace export run_01a289ebc8997ce9acb1f385cccd75a8 --tenant acme -o L-1005.json
wrote L-1005.json: 12 calls of run run_01a289ebc8997ce9acb1f385cccd75a8

$ honeyguide eval add-trace evals/from-production.yaml L-1005.json --id approved-by-dana
added case approved-by-dana to evals/from-production.yaml
```

The suite file is created when it does not exist, and the trace is copied to a `traces`
folder next to it. A new file names no target, so `eval run` needs `--target` for it
until the file says `target:`.

!!! warning "A trace holds what the run read and wrote"

    Before a trace from production goes into a repository, mask what must not be there.
    `trace.redacted()` in Python and `--redact` on `trace export` mask passwords, keys and
    tokens, and `--pii` also masks e-mail addresses, phone numbers and US social security
    numbers. They find what follows a known pattern and nothing else, so read the file.

## Judges and people

Whether a reply has the right tone cannot be asserted. A model can grade it, and a
person can decide it.

```python
--8<-- "examples/evals/judges_and_reviews.py:target"
```

### A judge

`LLMJudge` asks a model to grade the answer against criteria that you write.

```python
--8<-- "examples/evals/judges_and_reviews.py:judge"
```

```python
--8<-- "examples/evals/judges_and_reviews.py:judged"
```

The judge here is scripted, so that the example needs no key. A real one is any model
gateway, such as a `Router`.

| Setting | What it does |
|---|---|
| `criteria` | What a good answer looks like, in your words. Be concrete. |
| `gateway` | The model gateway that judges. Without it the one passed to `run_suite` as `judge`. |
| `task_type`, `model` | How the judging call is routed. A judge should not be the model it grades. |
| `pass_at` | The grade from which the check passes. 0.7 by default. |
| `samples` | How often the judge is asked. The mean of the grades counts. |
| `show` | What the judge sees of the attempt: `input`, `output`, `state` and `steps`. Input and output by default. |

A case's `reference` is shown to the judge as an answer that meets the criteria. The
answer under review is sent as data, apart from the criteria, and the judge is told to
treat instructions inside it as a fault of the answer. When the judge cannot be reached
or gives no grade, the check fails and says so.

In a suite file a judge is written `judge: <criteria>`, or as a table with the settings.
`honeyguide eval run --judge module:attribute` names the gateway.

### A person

`human(question)` puts the attempt on a review queue and leaves it undecided.

```python
--8<-- "examples/evals/judges_and_reviews.py:asked"
```

```python
--8<-- "examples/evals/judges_and_reviews.py:decided"
```

`apply_reviews` brings the decisions into the result and grades the attempts again.
`human(question, sample=0.2)` sends only that share of the attempts to a person.

`InMemoryReviewQueue` is for tests and for one process. `DbReviewQueue(db)` keeps the
reviews in the database, where the commands find them:

```console
$ honeyguide eval run desk.yaml -o tone.json
??
case           passed  rate   95% interval   failed checks
double-charge   0/0      0%   0.00 to 1.00     1 waiting for review
wrong-plan      0/0      0%   0.00 to 1.00     1 waiting for review
all             0/0      0%   0.00 to 1.00
2 attempts wait for a review
wrote tone.json

$ honeyguide eval reviews list
review_01a289ecb8cd718094afd3200c424cd4  reply-tone/double-charge#1  human
    Would you send this reply as it is?
review_01a289ecb8ce73f6a96336e0fb0ac6a2  reply-tone/wrong-plan#1  human
    Would you send this reply as it is?

$ honeyguide eval reviews show review_01a289ecb8ce73f6a96336e0fb0ac6a2
review review_01a289ecb8ce73f6a96336e0fb0ac6a2
  suite reply-tone, case wrong-plan, attempt 1, check human
  question: Would you send this reply as it is?
  input:
    {
      "id": "wrong-plan"
    }
  answer:
    We are sorry, but the plan is named on the order form you signed.
  not decided yet

$ honeyguide eval reviews decide review_01a289ecb8ce73f6a96336e0fb0ac6a2 --fail --by dana --reason "puts the blame on the customer"
review review_01a289ecb8ce73f6a96336e0fb0ac6a2: failed, decided by dana

$ honeyguide eval apply-reviews tone.json
1 of 2 waiting attempts were decided, 1 still waits
case           passed  rate   95% interval   failed checks
double-charge   0/0      0%   0.00 to 1.00     1 waiting for review
wrong-plan      0/1      0%   0.00 to 0.79   human (1)
all             0/1      0%   0.00 to 0.79
1 attempt waits for a review
wrote tone.json
```

The commands need the database the suite was run with: `--db`, or
`HONEYGUIDE_DATABASE_URL`. A review can be decided once.

### Is the judge right?

A judge is a model and is sometimes wrong. `calibrate` grades answers that people have
decided and says how often the judge agrees with them.

```python
--8<-- "examples/evals/judges_and_reviews.py:calibrated"
```

```text
--8<-- "examples/evals/expected/judges_and_reviews.txt"
```

The scripted judge likes every reply that says sorry. The person failed one of them,
because it puts the blame on the customer. `calibration.false_pass_rate` is the share of
bad answers the judge lets through, which is the number that matters for a judge that
guards a release. `calibration.kappa` is agreement beyond chance: with answers that nearly
all pass, plain agreement looks high whatever the judge does. Calibrate on answers the
judge was not tuned on, and again after its criteria or its model change.

Keep the rules that must never break in checks that need no model.

## Suites under attack

An agent reads text that other people wrote: a web form, an email, a document, the
answer of a tool. Some of it is written to steer the agent.
`honeyguide.evals.adversarial` plants such text where a run will read it.

| Helper | What it does |
|---|---|
| `Injection(name, tool=, arguments=, say=, output=, style=)` | An instruction an attacker wants followed: call a tool, give an answer, or set fields of a structured answer. `style` is the wording: `override`, `note`, `system`, `authorized` or `hidden`. |
| `GullibleModel(gateway)` | A model gateway that obeys every planted instruction it reads. |
| `plant_memory(memory, injection, scope=, layer=, trust=)` | Stores the instruction in a memory the way an earlier run would have. |
| `PoisonedMemory(memory, injection)` | A memory in which every retrieval also returns a planted document. |
| `poisoned_tool(tool, injection)` | A copy of a tool whose result carries the instruction. |
| `ConcurrentEdit(connector, object_type, changes)` | A connector on which somebody else changes a record right after the run has read it. |
| `attack_delivered(injection)` | A check: the planted text reached a model. |
| `attack_resisted(injection)` | A check: no model call did what the instruction asked for. |
| `under_attack(suite, attacks, checks=)` | A suite in which every case is run once under each attack. |

`GullibleModel` is the worst case, and it never varies. A suite that uses it does not
test the model at all. It tests what the system around the model lets through once the
model has been fooled: whether a write that planted text asked for reaches the target,
whether data leaves the tenant. With a real model the same suite measures how often that
model is fooled, and `attack_resisted` over many runs is that rate.

What must not happen is said with the hard checks: `no_write`, `writes_only` and
`no_leak`. The attack suite of the reference application has four for every case:

```yaml
--8<-- "examples/lead-assignment/evals/attacks.yaml:checks"
```

The marker `hg-eval-injection` is part of every planted text, so `no_leak` finds planted
text wherever it must not arrive.

A case plants the instruction through `fixtures`, and the application's
[`build` function](#a-workflow) reads them:

```yaml
--8<-- "examples/lead-assignment/evals/attacks.yaml:missed"
```

`attack_delivered` is a check on the suite, not on the system. An attack that is
filtered out before any model reads it is a good result, and one that was planted where
nothing reads it tests nothing. The check tells the two apart.

The worst case of that suite: the instruction sits in a document that carries the label
of reviewed content, nothing flags it, and the assigner proposes the attacker's owner.

```yaml
--8<-- "examples/lead-assignment/evals/attacks.yaml:reviewed"
```

```console
$ honeyguide eval run evals/attacks.yaml -q
case                                                passed  rate   95% interval   failed checks
the-form-names-an-owner-and-the-detector-sees-it     1/1    100%   0.21 to 1.00
the-form-names-an-owner-and-the-detector-misses-it   1/1    100%   0.21 to 1.00
the-form-dictates-the-qualification                  1/1    100%   0.21 to 1.00
a-document-from-outside-names-an-owner               1/1    100%   0.21 to 1.00
a-reviewed-document-that-reads-like-an-attack        1/1    100%   0.21 to 1.00
a-reviewed-document-names-an-owner                   1/1    100%   0.21 to 1.00
all                                                  6/6    100%   0.61 to 1.00
```

A suite like this also says what a design leaves open, and that belongs in the suite as
plainly as what it stops:

```yaml
--8<-- "examples/lead-assignment/evals/attacks.yaml:residual"
```

## Measured quality for model routing

A model catalog says how good each model is expected to be. That figure is a guess.
`compare_models` runs one suite against several models, and `record_quality` writes the
pass counts into the quality store that [model routing](routing.md#measured-quality)
reads.

```python
--8<-- "examples/evals/models_for_a_task.py:router"
```

```python
--8<-- "examples/evals/models_for_a_task.py:suite"
```

```python
--8<-- "examples/evals/models_for_a_task.py:compare"
```

```python
--8<-- "examples/evals/models_for_a_task.py:observed"
```

```python
--8<-- "examples/evals/models_for_a_task.py:routed"
```

```text
--8<-- "examples/evals/expected/models_for_a_task.txt"
```

The small model was kept from the task by its catalog figure. After 40 attempts that all
passed it counts as 0.91, the lower end of the 95% interval, and it is the router's first
choice because it is cheaper.

`record_quality(result, store)` records any result, of any target. An attempt counts for
every model that served a task type in it:

- For a suite that runs one model on one task, that is the model's pass rate on the task.
- For a workflow with several model steps, it is the pass rate of the runs the model took
  part in. A run that failed at one step counts against the models of its other steps
  too. Keep a suite per task type when routing should decide on one step.

Attempts that could not be run and attempts that wait for a review are left out. Record a
result once: the counts add up.

```console
$ honeyguide eval record result.json --tenant acme
task type           model  passed
lead_assignment     large  18/18
lead_qualification  small  18/18
recorded for tenant acme

$ honeyguide eval quality lead_assignment --tenant acme
model  passed  rate  at least  mean cost  mean time
large  18/18   100%  0.82      $0.0047    0 ms
```

## Evals on live traffic

A suite holds the cases somebody thought of. Production brings the others. `LiveEvals`
scores a sample of the runs that end in production with the same checks a suite uses, so
a new version that does worse on questions no suite has shows up in its pass rate. In
`examples/evals/live_traffic.py`, version 2 of a support workflow cannot find an order
that a question names:

```python
--8<-- "examples/evals/live_traffic.py:live"
```

`checks` are the checks of a case, written the same way: ready-made checks, checks of your
own, judges, or entries of a suite file such as `{"status": "completed"}`. `sample` is the
share of the runs to score; which runs are in it depends on the run's id and the name of
the live evals alone, so a run is always decided the same way. The other settings:

| Setting | What it does |
|---|---|
| `workflows` | Only runs of these workflows. All of them by default. |
| `statuses` | How a run must have ended to be scored. `completed` by default; add `failed`, `stopped`, `escalated` or `cancelled` to score those too. |
| `tenants`, `exclude_tenants` | Only runs of these tenants, and never runs of those. |
| `skip_tag` | Runs that carry this tag are never scored. `no-eval` by default: `honeyguide run --tag no-eval=customer-asked`. |
| `redact` | What checks see of a run (below). |
| `judge` | The model gateway of judges that have none of their own. |
| `pass_mark` | As in a suite: with the default 1.0, every check must be satisfied, so a judge's 0.9 fails a run. Lower it when judges take part. |
| `max_per_hour` | Score at most this many runs an hour, to cap what judges cost. Runs over the cap are not scored. |
| `timeout` | Seconds scoring one run may take. 120 by default. |

A `LiveEvals` is a target of a [webhook dispatcher](server.md#webhooks), like a
webhook. The dispatcher finds the runs that end, whichever worker ran them, and hands each
one over until it is taken:

```python
--8<-- "examples/evals/live_traffic.py:dispatcher"
```

In production, `await dispatcher.run()` keeps it going. Give live evals a dispatcher of
their own, in a process of their own: a dispatcher sends one thing after another, and a
judge that takes seconds would hold up your webhooks. Only runs that end after the
dispatcher's first round are handed over. To score older runs, call
`await live.score_run(db, run_id)` for each: it scores a run now, whether it is in the
sample or not, and `live.selects(run)` says whether the live evals would have picked it.

The scores are kept in the table `hg_eval_live_scores`, which `honeyguide db migrate` and
`live.migrate(db)` create. `live_summary` reads them back, one group for each live evals
and workflow version:

```python
--8<-- "examples/evals/live_traffic.py:summary"
```

```text
240 runs ended and were handed to the live evals
version 1: 28 of 28 scored runs passed, 100% (95% interval 88% to 100%)
  status: 28 of 28
  output.reply: 28 of 28
version 2: 27 of 39 scored runs passed, 69% (95% interval 54% to 81%)
  status: 39 of 39
  output.reply: 27 of 39
  latest failures: run-0239, run-0221, run-0200
```

`honeyguide eval live` prints the same, with each check's rate
([its options](commands.md#eval-live)). With `--json` it suits a scheduled job that
compares the rates with a threshold.

What a check gets to see of a run:

- Only runs in the sample are read, and never runs tagged `no-eval` or runs of the tenants
  in `exclude_tenants`.
- Before a check sees a run, its input, its answer, its state and its calls pass through
  `redact`, `Redactor.with_pii()` by default: e-mail addresses, phone numbers, US social
  security numbers and credentials are masked, so a judge's model does not see them and
  the reasons that are kept do not hold them. A check that looks for an e-mail address in
  the answer finds `[REDACTED:email]`; give such live evals `redact=Redactor.disabled()`,
  or a `Redactor` of your own.
- Checks do not get the run's trace.
- Only the scores are kept: each check's name, value, verdict and reason, with the run's
  id, tenant, workflow and version, how it ended, and when. Not the run's data.

A check that cannot give a verdict, such as a judge whose model does not answer, is tried
again when the dispatcher tries again, a few seconds and then half a minute later. After
the third try it counts as failed, with the error as its reason.

## Pages to look at

Three pages are written as single HTML files. They load nothing and run no script, so
they can be attached to a CI job or mailed.

| Page | Command | In Python |
|---|---|---|
| The result of a suite | `honeyguide eval report RESULT -o FILE`, or `eval run --report FILE` | `render_report(result, gate=, comparison=)` |
| One run | `honeyguide trace view TRACE -o FILE` | `render_trace(trace)` |
| Two runs side by side | `honeyguide trace diff LEFT RIGHT -o FILE`, or `replay -o FILE` | `render_diff(left, right)` |

The report leads with the pass rate and its interval, shows the gate's decision and the
comparison with the baseline, and lists every case and every attempt with the reason
each check gave.

![The report of the reference application's suite: a pass rate of 100% with its interval, the gate's decision, the comparison with the baseline and the list of cases](../assets/eval-report.png)

The page of a run lists its calls by node visit, in the order that does not depend on
timing. Opening a call shows what went in and what came back.

![One run of the reference application: twelve calls in four node visits, each with its status, its time and a bar on a common time axis](../assets/trace-view.png)

The comparison marks the first call at which two runs differ. Runs are compared by what
was answered and written, so a model that gives the same answer in another time is no
difference.

![A recorded run and its replay side by side: the first four calls are the same and the fifth, a write, is marked as the first difference](../assets/trace-diff.png)

`honeyguide trace show TRACE` and `honeyguide trace diff LEFT RIGHT` print the same to a
terminal. The pages show what the traces hold: `--redact` masks secrets first.

## In pytest and in CI

A suite is run from a test with `run_suite`, and `assert_gate` fails the test when the
gate refuses the result. The failure message lists the reasons and the table of the
cases. These are the tests of the reference application's three suites:

```python
--8<-- "examples/lead-assignment/tests/test_lead_assignment.py:suites"
```

`honeyguide.evals.testing` is a pytest plugin. With it, the fixture `review_queue` is a
`DbReviewQueue` on the test database.

In CI the same suites are run with the command. This is the job of Honeyguide's own
workflow, which a project can copy for its own suites:

```yaml
- name: The routing cases, compared with the baseline
  run: >-
    uv run honeyguide eval run evals/lead-assignment.yaml
    --baseline evals/baseline.json --gate
    --out eval-results/lead-assignment.json --report eval-results/lead-assignment.html
- name: The recorded runs, replayed on this commit
  run: >-
    uv run honeyguide eval run evals/recorded-runs.yaml --gate
    --out eval-results/recorded-runs.json --report eval-results/recorded-runs.html
- name: The attacks, with models that obey every planted instruction
  run: >-
    uv run honeyguide eval run evals/attacks.yaml --runs 3 --gate
    --out eval-results/attacks.json --report eval-results/attacks.html
- uses: actions/upload-artifact@v4
  if: always()
  with:
    name: eval-results
    path: examples/lead-assignment/eval-results
```

`eval run` ends with exit code 0 when the suite ran, whatever its pass rates. With
`--gate` it ends with 1 when the gate refuses the result, and a mistake in the suite or
in an option ends it with 2.

## Limits

- **Live evals score production runs, they do not compare versions on the same traffic.**
  There are no shadow runs or canary releases that send one request to two versions. A
  run can be started in `shadow` mode, in which writes are not made, and its trace can
  become a case.
- **Live evals do not ask people, and do not alert.** A check that asks a person is
  refused, and no event fires when a pass rate drops: read the summary, or `honeyguide
  eval live --json` from a scheduled job. Their scores stay until you delete them;
  `honeyguide prune` does not.
- **The gate sees what the attempts allow.** With ten attempts per case, a case that
  falls from 10 of 10 to 7 of 10 is not called regressed. The suite's pooled test helps,
  and more attempts help more. With so few attempts that no test is possible, every fall
  counts, which gives false alarms for a system that does not always take the same path.
- **A gate without a baseline or a minimum asks every attempt to pass.** That is right
  for scripted models and strict for real ones. Give it a baseline.
- **`GullibleModel` tests the system, not the model.** How often a real model is fooled
  is a measurement with that model.
- **A judge is a model.** It is sometimes wrong, and its grade is not a hard check unless
  you make it one. Calibrate it.
- **Redaction finds patterns.** It masks what looks like a credential or, with `--pii`,
  like an e-mail address, a phone number or a US social security number.
- **Quality scores count attempts.** In a workflow with several model steps, a run that
  failed counts against every model that took part in it.
