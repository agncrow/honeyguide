# Lead assignment

The reference application for [Honeyguide](https://agncrow.github.io/honeyguide/). It
assigns inbound sales leads in a simulated CRM, and it uses every part of the framework
once.

```
qualifier  --(QualifiedLead)-->  shortlist  -->  assigner  -->  wrap_up
```

* **qualifier** is an agent. It reads what a stranger typed into the web form and looks
  the company up. It cannot write anything. All it can pass on is a segment, a region, a
  rating and a score, in a handoff that has no field for text.
* **shortlist** is plain code. It records the qualification and reads from the CRM who
  could take the lead.
* **assigner** is an agent. It never sees the text from the web form. It chooses the owner
  by the tenant's routing rules, which it gets from memory, and proposes the assignment.
* **wrap_up** reads back what the CRM holds.

Every write is a proposal to the action plane. The rules in `actions.py` refuse an owner
who is inactive, out of the office or from another region, and a lead that has an owner
already. When the detector flags a lead's text as a suspected prompt injection, the
default policy holds that lead's writes for a person.

## Run it

From the repository root, after `uv sync --all-groups`:

```bash
uv run python -m lead_assignment            # five leads, one of them hostile
uv run pytest examples/lead-assignment      # the tests
```

The evaluation suite, against the baseline in this folder:

```bash
cd examples/lead-assignment
uv run honeyguide eval run evals/lead-assignment.yaml --baseline evals/baseline.json --gate
```

The models are scripted (`models.py`), so nothing here needs a key.

## The files

| File | What is in it |
|---|---|
| `src/lead_assignment/workflow.py` | The graph, the two agents, the handoff between them |
| `src/lead_assignment/actions.py` | The two writes and their rules |
| `src/lead_assignment/models.py` | The model catalog, the routing policy, the scripted models |
| `src/lead_assignment/app.py` | `build_app`: the runtime, the action plane, memory and the router on one database |
| `src/lead_assignment/data.py` | The demonstration data |
| `src/lead_assignment/evals.py` | The target and a check of the evaluation suite |
| `evals/lead-assignment.yaml` | The evaluation suite |
| `evals/baseline.json` | The result later runs are compared with |
| `tests/test_lead_assignment.py` | The tests |

## License

MIT or Apache-2.0, at your option.
