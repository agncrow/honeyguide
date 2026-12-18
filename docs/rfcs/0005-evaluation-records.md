# RFC 0005: The evaluation records

| | |
|---|---|
| Status | Accepted |
| Schema version | `honeyguide.eval-result/v1` for a result, `honeyguide.eval-baseline/v1` for a baseline |
| Code | `honeyguide.evals.case`, `honeyguide.evals.runner`, `honeyguide.evals.scoring`, `honeyguide.evals.baseline` |
| Guide | [Evaluation](../guides/evals.md) |

## Summary

An evaluation leaves three files behind: the *suite*, which says what was asked and what
a good run looks like, the *result* of one run of the suite, and the *baseline*, which
is the result somebody accepted. This RFC fixes the three formats, and the rules by
which a reader gets from the attempts in a result to a verdict.

## Why this needs a contract

These files outlive the process that wrote them. A suite and its baseline are committed
next to the code and read by every later CI run. A result is written by one job and
read by others: the gate, the report page, the command that brings in a person's
reviews, a dashboard of your own. A release gate is only worth having if two versions of
Honeyguide read the same baseline the same way, and if a suite that asks for a check a
reader does not know fails loudly instead of passing without it.

## The suite file

A suite file is a YAML file (`.yaml`, `.yml`) or a JSON file (`.json`) that holds one
table.

```yaml
--8<-- "docs/rfcs/examples/eval-suite.yaml"
```

The [evaluation guide](../guides/evals.md#suite-files) says what each key is for. The
keys of the suite are `suite`, `description`, `target`, `imports`, `scope`, `runs`,
`pass_mark`, `checks`, `defaults`, `cases` and `metadata`. `name` is read as another
spelling of `suite`. The keys of a case are `id`, `description`, `input`, `expect`,
`scope`, `tags`, `fixtures`, `events`, `runs`, `budget`, `trace`, `replay`, `reference`
and `metadata`. `defaults` takes `scope`, `tags`, `fixtures`, `events`, `runs`,
`budget`, `replay`, `expect` and `metadata`.

Rules:

1. The reader is strict. A key it does not know, in the suite, in `defaults` or in a
   case, is an error, and so is a check whose name is not registered. A suite is never
   run with a part of it left out.
2. `suite` is the name results, baselines and quality scores are filed under. A suite
   that is renamed starts a new history.
3. A case `id` starts with a letter or a digit and continues with letters, digits, `.`,
   `_`, `:` and `-`. It is unique in the suite. A baseline is keyed by it, so a case
   that is renamed is a new case, and the case under the old name counts as missing.
4. A check is a table with exactly one registered check name, whose value is the
   check's arguments, and optionally `weight` (a number that is not negative), `hard`
   (true or false) and `name`. A table of arguments is passed by keyword and any other
   value as the one positional argument. A check without arguments may be written as
   its name alone.
5. The checks of a case are the suite's `checks`, then the `expect` of `defaults`, then
   the case's own `expect`. The scores of an attempt are in that order.
6. `defaults` are merged into every case. `expect` and `tags` are put in front of the
   case's own. `fixtures` and `metadata` are merged key by key, and the case wins. Every
   other default applies to a case that does not set the key itself.
7. `runs` is a whole number of at least 1. A case's `runs` wins over the suite's.
   `pass_mark` is above 0 and at most 1.
8. `scope` is a tenant id, or a table with a scope. An attempt runs with the scope of
   its case, else with the scope of the recorded run the case was made from, else with
   the suite's scope, else for the tenant `eval`.
9. `trace` names a file that holds a trace record ([RFC 0004](0004-trace-record.md)),
   relative to the folder of the suite file, or holds the record itself. `replay` is
   `recorded`, `evidence` or `live`. A case with a trace and no `input` takes the input
   of the recorded run.
10. `imports` are imported before the checks are read. `target` is not looked at until
    the suite is run.

`save_suite` writes this format. It puts each recorded trace into the folder `traces`
next to the suite file, under the case's id with every character other than letters,
digits, `.`, `_` and `-` replaced by `_`. A check that was built from a Python function
cannot be written.

## The result

`run_suite` returns a `SuiteResult`, and `SuiteResult.save` writes it as JSON. The
example below is the result of the suite above, run against a model that calls every
ticket with the word *invoice* a billing question.

??? example "A complete result"

    ```json
    --8<-- "docs/rfcs/examples/eval-result.json"
    ```

| Field | Meaning |
|---|---|
| `schema_version` | `honeyguide.eval-result/v1`. |
| `suite` | The suite's name. |
| `target` | The name of what was run. |
| `runs_per_case` | How often each case was attempted, unless the case set its own number. |
| `pass_mark` | The weighted score an attempt needed. |
| `started_at`, `finished_at` | Times in seconds since the epoch. |
| `cases` | One entry per case that was run, in the order of the suite. |
| `metadata` | The suite's `metadata` with the caller's on top, for example a commit. |

A case has `case_id`, `description`, `tags` and its `attempts`, in order.

| Field of an attempt | Meaning |
|---|---|
| `attempt` | The number of the attempt, from 1. |
| `passed` | `true`, `false`, or `null` while a score waits for a person. |
| `score` | The weighted mean of the scores that count. See the rules. |
| `hard_failed` | A hard check failed. |
| `scores` | What every check said. |
| `status` | How the attempt ended: `completed` unless the target says otherwise, the final status of a workflow run, or `error` when the target raised. |
| `error` | The error message of a failed attempt. |
| `output` | The answer, as JSON. |
| `usage` | `model_calls`, `tool_calls`, `tokens` and `cost_usd` of the attempt. |
| `latency_ms` | How long the attempt took. |
| `model_use` | By task type: the `model` that served it, the number of `calls`, their `cost_usd` and `latency_ms`. |
| `trace_file` | Where the trace of the attempt was saved, if it was. |

| Field of a score | Meaning |
|---|---|
| `name` | The name of the check: the one given in the suite, or the kind of check. |
| `value` | Between 0 and 1. A yes-or-no check gives 1 or 0. |
| `passed` | Whether the check itself is satisfied. |
| `reason` | Why not, in a sentence. |
| `weight`, `hard` | As the suite set them. |
| `pending`, `review_id` | The score waits for a person, and the entry in the review queue. |
| `details` | Whatever else the check kept, such as a judge's answer. The keys belong to the check. |

Rules:

1. Nothing that can be computed is stored. A reader counts for itself: the *runs* of a
   case are its attempts whose `passed` is not `null`, its *passes* are the attempts
   whose `passed` is `true`, and its pass rate is passes divided by runs. The interval
   shown next to a pass rate is the 95% Wilson interval of those two numbers.
2. The `score` of an attempt is the mean of `value`, weighted by `weight`, over the
   scores that are neither pending nor hard. With no such score it is 1.
3. An attempt has passed when no hard check failed, no score is pending and `score` is
   at least `pass_mark`. A failed hard check fails the attempt whatever the other
   scores are. Otherwise a pending score leaves `passed` at `null`.
4. An attempt with the status `error` could not be run. Its checks were not run
   either: `passed` is `false`, and its one score, named `status`, holds the error. A
   result that holds such an attempt cannot become a baseline.
5. An `output` whose JSON text is longer than 20,000 characters is stored as a string
   instead: the first 20,000 characters of that text and a note of its full length.
6. When a person's reviews are brought in, each pending score that has been decided
   gets the reviewer's `passed`, `value` and `reason`, `pending` becomes `false`,
   `details.reviewer` names the reviewer, and the attempt is graded again by rules 2
   and 3. Nothing else in the result changes.
7. Two checks of the same kind that were given no `name` have the same `name` in the
   result. A reader that counts failures by name counts them together.

## The baseline

`promote` makes a baseline from a result, and `Baseline.save` writes it. It is a small
file that belongs in the repository, next to the suite. This is the baseline of the
result above:

```json
--8<-- "docs/rfcs/examples/eval-baseline.json"
```

| Field | Meaning |
|---|---|
| `schema_version` | `honeyguide.eval-baseline/v1`. |
| `suite` | The suite's name. |
| `created_at` | When the baseline was taken, in seconds since the epoch. |
| `cases` | By case id: `passes`, `runs`, `mean_score` and `mean_cost_usd`. |
| `metadata` | The `metadata` of the result it was made from. |

Rules:

1. `passes` and `runs` are counted as in rule 1 of the result, so attempts that still
   wait for a person are left out. `mean_score` is the mean `score` of the same
   attempts, rounded to six decimal places. `mean_cost_usd` is the mean cost of all
   attempts of the case, rounded to eight.
2. A baseline holds no inputs, no outputs and no traces.
3. A result is compared with a baseline case by case, by case id. A case the baseline
   does not have is `new`. A case the baseline has and the result does not is
   `missing`. The other verdicts are `regressed`, `improved` and `unchanged`, and the
   [guide](../guides/evals.md#baselines-and-the-gate) says how they are reached.
4. A baseline may hold a case that fails, as the one above does. The gate then objects
   when the case gets worse than it was, not because it fails.

## Versions

The result and the baseline follow the [stability rules](index.md#stability) of all
versioned records: each names its schema version, and a reader rejects a version it
does not know.

The suite file has no version. People write it, and rule 1 of the suite file does the
work a version would do: a file that uses a key or a check a reader does not know is
refused by that reader. Keys and checks are added over time. A key or a check is not
removed, and does not change its meaning, without a note in the changelog.

## Not covered

The comparison and the gate's decision are computed each time and not stored. The
tables of the review queue and of the quality scores that the router reads, the file of
an attack suite and the HTML pages are outside this RFC. The
[evaluation guide](../guides/evals.md) describes them.
