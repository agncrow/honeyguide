# Examples

Every example here is a file in the repository that you can run. Its output is recorded
next to it and checked by the test suite on every commit, so what a page shows is what
the code prints.

Run them from the repository root after
[installing Honeyguide](../getting-started/installation.md#install). None of them needs a
database server or an API key: they use SQLite, a scripted model or a scripted provider
where a model is involved, and the simulated CRM where a system of record is involved.

<div class="grid cards" markdown>

-   :material-rocket-launch-outline:{ .lg .middle } **Quickstart**

    ---

    Workflows, agents, crashes, waiting for a person and replay. Eight scripts, the
    place to start.

    [:octicons-arrow-right-24: Quickstart examples](quickstart.md)

-   :material-shield-check-outline:{ .lg .middle } **Safe actions**

    ---

    Changing records in another system through the action plane: approval, untrusted
    text, guards, a target that misbehaves and a crash during a write.

    [:octicons-arrow-right-24: Safe action examples](write-back.md)

-   :material-database-search-outline:{ .lg .middle } **Memory**

    ---

    Storing, retrieving and forgetting, who can read what, and what untrusted text in
    memory does to a write.

    [:octicons-arrow-right-24: Memory examples](memory.md)

-   :material-call-split:{ .lg .middle } **Routing**

    ---

    A model for each call: failures, policies, budgets, checked output, caches, speed,
    the provider adapters and a run against a real model.

    [:octicons-arrow-right-24: Routing examples](routing.md)

-   :material-clipboard-check-outline:{ .lg .middle } **Evaluation**

    ---

    Suites, checks and scores, a baseline and a gate, recorded runs as cases, judges
    and people, and an agent evaluated over many attempts.

    [:octicons-arrow-right-24: Evaluation examples](evals.md)

-   :material-test-tube:{ .lg .middle } **Testing**

    ---

    Tests with pytest for a workflow, for governed writes, for memory and for routing,
    with the test doubles that ship with Honeyguide.

    [:octicons-arrow-right-24: Testing examples](testing.md)

-   :material-console:{ .lg .middle } **Command line**

    ---

    The smallest application the `honeyguide` command can run, and the commands
    that start a run, work on it and list it.

    [:octicons-arrow-right-24: A small application](command-line.md)

-   :material-account-switch-outline:{ .lg .middle } **Reference application**

    ---

    Lead assignment against a simulated CRM: two agents, a constrained handoff,
    governed writes, memory, routing, and its own tests and eval suites.

    [:octicons-arrow-right-24: Lead assignment](lead-assignment.md)

</div>

## Find an example by what you want to do

| You want to | Run | Read |
|---|---|---|
| See a workflow and its journal | `examples/quickstart/first_workflow.py` | [Quickstart](quickstart.md#a-first-workflow) |
| Build the smallest agent | `examples/quickstart/first_agent.py` | [Quickstart](quickstart.md#a-first-agent) |
| Survive a crash | `examples/quickstart/crash_and_resume.py` | [Quickstart](quickstart.md#crash-and-resume) |
| Wait for a person | `examples/quickstart/wait_for_a_person.py` | [Quickstart](quickstart.md#wait-for-a-person) |
| Give an agent tools and a budget | `examples/quickstart/agent_with_tools.py` | [Quickstart](quickstart.md#an-agent-with-tools) |
| Hand work from one agent to another | `examples/quickstart/two_agents.py` | [Quickstart](quickstart.md#two-agents) |
| Change a record in another system | `examples/write-back/first_action.py` | [Safe actions](write-back.md#a-first-governed-write) |
| Have a person approve a change | `examples/write-back/approve_a_change.py` | [Safe actions](write-back.md#approve-a-change) |
| Keep untrusted external content from steering a write | `examples/write-back/constrained_values.py` | [Safe actions](write-back.md#constrained-values) |
| Write once, even when the worker dies mid-write | `examples/write-back/crash_during_a_write.py` | [Safe actions](write-back.md#a-crash-during-a-write) |
| Retrieve with sources and trust labels | `examples/memory/first_retrieval.py` | [Memory](memory.md#a-first-retrieval) |
| Keep tenants and users apart in memory | `examples/memory/who_can_read.py` | [Memory](memory.md#who-can-read-what) |
| Erase everything about one person | `examples/memory/episodes_and_erasure.py` | [Memory](memory.md#episodes-and-erasure) |
| Fall back when a model fails | `examples/routing/when_models_fail.py` | [Routing](routing.md#when-models-fail) |
| Cap what a tenant spends on models | `examples/routing/budgets.py` | [Routing](routing.md#budgets) |
| Call Claude or a local model server | `examples/routing/real_model.py` | [Routing](routing.md#a-real-model) |
| Measure how often an agent gets it right | `examples/evals/evaluate_an_agent.py` | [Evaluation](evals.md#evaluate-an-agent) |
| Stop a release that got worse | `examples/evals/baseline_and_gate.py` | [Evaluation](evals.md#a-baseline-and-a-gate) |
| Turn a recorded run into test cases | `examples/evals/recorded_runs.py` | [Evaluation](evals.md#recorded-runs-as-cases) |
| Test a workflow with pytest | `examples/testing/test_invoice_workflow.py` | [Testing](testing.md) |
| See all five areas in one application | `uv run python -m lead_assignment` | [Reference application](lead-assignment.md) |

Start a script with `uv run python <path>`, and a test file with `uv run pytest <path>`.
