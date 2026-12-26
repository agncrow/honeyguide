# Examples

Every example here is a file in the repository that you can run. Its output is recorded
next to it and checked by the test suite on every commit, so what a page shows is what
the code prints.

Run them from the repository root after
[installing Honeyguide](../getting-started/installation.md#install). None of them needs a
database server or an API key: they use SQLite, a scripted model or a scripted provider
where a model is involved, and the simulated CRM where a system of record is involved.

<div class="grid cards" markdown>

-   :material-restart:{ .lg .middle } **Crash demo**

    ---

    A worker is killed with `kill -9` in the middle of a refund, and another worker
    finishes the run: one refund, no model call repeated. One file, runs after
    `pip install`.

    *Beginner · no API key*

    [:octicons-arrow-right-24: Crash demo](crash-demo.md)

-   :material-rocket-launch-outline:{ .lg .middle } **Quickstart**

    ---

    Workflows, agents, crashes, waiting for a person and replay. Eight scripts, the
    place to start.

    *Beginner · no API key*

    [:octicons-arrow-right-24: Quickstart examples](quickstart.md)

-   :material-shield-check-outline:{ .lg .middle } **Safe actions**

    ---

    Changing records in another system through the action plane: approval, untrusted
    external text, guards, failures of the target system and a crash during a write.

    *Intermediate to advanced · no API key*

    [:octicons-arrow-right-24: Safe action examples](write-back.md)

-   :material-graph-outline:{ .lg .middle } **LangGraph**

    ---

    A LangGraph agent whose refund tool waits for a person's approval and is made
    once, even when the model asks for it again.

    *Beginner · no API key*

    [:octicons-arrow-right-24: LangGraph examples](langgraph.md)

-   :material-database-search-outline:{ .lg .middle } **Memory**

    ---

    Storing, retrieving and forgetting, access control, and what untrusted text in
    memory does to a write.

    *Beginner to intermediate · no API key*

    [:octicons-arrow-right-24: Memory examples](memory.md)

-   :material-call-split:{ .lg .middle } **Routing**

    ---

    A model for each call: failures, policies, budgets, checked output, caches, speed,
    the provider adapters and a run against a real model.

    *Intermediate · a key only for the live run*

    [:octicons-arrow-right-24: Routing examples](routing.md)

-   :material-clipboard-check-outline:{ .lg .middle } **Evaluation**

    ---

    Suites, checks and scores, a baseline and a gate, recorded runs as cases, judges
    and people, and an agent evaluated over many attempts.

    *Intermediate to advanced · no API key*

    [:octicons-arrow-right-24: Evaluation examples](evals.md)

-   :material-connection:{ .lg .middle } **MCP**

    ---

    An agent uses an MCP server's tools, and any MCP client uses them through the
    governed proxy. Reads pass; a refund waits for a person and is sent once.

    *Intermediate · no API key*

    [:octicons-arrow-right-24: MCP examples](mcp.md)

-   :material-api:{ .lg .middle } **HTTP API**

    ---

    A service starts a run over HTTP, a person approves its change, and a webhook
    receiver checks each notification's signature.

    *Intermediate · no API key*

    [:octicons-arrow-right-24: HTTP API example](server.md)

-   :material-test-tube:{ .lg .middle } **Testing**

    ---

    Tests with pytest for a workflow, for safe actions, for memory and for routing,
    with the test doubles that ship with Honeyguide.

    *Intermediate · no API key*

    [:octicons-arrow-right-24: Testing examples](testing.md)

-   :material-console:{ .lg .middle } **Command line**

    ---

    The smallest application the `honeyguide` command can run, and the commands
    that start a run, work on it and list it.

    *Intermediate · no API key*

    [:octicons-arrow-right-24: A small application](command-line.md)

-   :material-account-switch-outline:{ .lg .middle } **Reference application**

    ---

    Lead assignment against a simulated CRM: two agents, a constrained handoff,
    safe actions, memory, routing, and its own tests and eval suites.

    *Advanced · no API key*

    [:octicons-arrow-right-24: Lead assignment](lead-assignment.md)

</div>

## Find an example by what you want to do

Each example links to its section, which shows the command that runs it. The level says
how much of Honeyguide an example assumes you know, and the time is an estimate for
reading the section and running the example.

<div class="hg-compare" markdown>

| You want to | Example | Level | Time | API key |
|---|---|---|---|---|
| See a workflow and its journal | [`first_workflow.py`](quickstart.md#a-first-workflow) | Beginner | 5 min | No |
| Build the smallest agent | [`first_agent.py`](quickstart.md#a-first-agent) | Beginner | 5 min | No |
| Run the same agent on Claude, OpenAI or a model on your machine | [`first_agent_*.py`](../getting-started/first-agent.md#the-whole-script) | Beginner | 10 min | Yes, except for a model on your machine |
| Watch an agent survive a crash in the middle of a refund | [`crash_demo.py`](crash-demo.md) | Beginner | 5 min | No |
| Survive a crash | [`crash_and_resume.py`](quickstart.md#crash-and-resume) | Beginner | 5 min | No |
| Wait for a person | [`wait_for_a_person.py`](quickstart.md#wait-for-a-person) | Beginner | 10 min | No |
| Give an agent tools and a budget | [`agent_with_tools.py`](quickstart.md#an-agent-with-tools) | Beginner | 10 min | No |
| Hand work from one agent to another | [`two_agents.py`](quickstart.md#two-agents) | Intermediate | 10 min | No |
| Change a record in another system | [`first_action.py`](write-back.md#a-first-governed-write) | Intermediate | 10 min | No |
| Have a person approve a change | [`approve_a_change.py`](write-back.md#approve-a-change) | Intermediate | 10 min | No |
| Keep untrusted external content from steering a write | [`constrained_values.py`](write-back.md#constrained-values) | Advanced | 20 min | No |
| Keep a write from being repeated when the worker dies mid-write | [`crash_during_a_write.py`](write-back.md#a-crash-during-a-write) | Advanced | 15 min | No |
| Let an agent use an MCP server's tools, with its writes governed | [`governed_tools.py`](mcp.md#an-agent-uses-an-mcp-servers-tools) | Intermediate | 10 min | No |
| Put Claude Desktop, Cursor or any MCP client behind policy and approval | [`governed_proxy.py`](mcp.md#any-mcp-client-through-the-proxy) | Intermediate | 10 min | No |
| Start runs and decide approvals over HTTP, with webhooks | [`runs_and_approvals.py`](server.md#a-run-and-its-approval) | Intermediate | 10 min | No |
| Retrieve with sources and trust labels | [`first_retrieval.py`](memory.md#a-first-retrieval) | Beginner | 5 min | No |
| Keep tenants and users apart in memory | [`who_can_read.py`](memory.md#who-can-read-what) | Intermediate | 10 min | No |
| Erase everything about one person | [`episodes_and_erasure.py`](memory.md#episodes-and-erasure) | Intermediate | 15 min | No |
| Fall back when a model fails | [`when_models_fail.py`](routing.md#when-models-fail) | Intermediate | 10 min | No |
| Cap what a tenant spends on models | [`budgets.py`](routing.md#budgets) | Intermediate | 10 min | No |
| Call Claude or a local model server | [`real_model.py`](routing.md#a-real-model) | Intermediate | 10 min | Only for a live run |
| Measure how often an agent gets it right | [`evaluate_an_agent.py`](evals.md#evaluate-an-agent) | Intermediate | 15 min | No |
| Stop a release that got worse | [`baseline_and_gate.py`](evals.md#a-baseline-and-a-gate) | Intermediate | 10 min | No |
| Turn a recorded run into test cases | [`recorded_runs.py`](evals.md#recorded-runs-as-cases) | Advanced | 15 min | No |
| Test a workflow with pytest | [`test_invoice_workflow.py`](testing.md) | Intermediate | 10 min | No |
| See all five areas in one application | [`lead-assignment`](lead-assignment.md) | Advanced | 30 min | No |

</div>

Start a script with `uv run python <path>`, and a test file with `uv run pytest <path>`.
