# Security and compliance mapping

A team that puts agents in front of its systems of record is asked two questions before it
ships: which of the known agent risks does this handle, and what does it give us for the
rules we are under. This page answers them for two common references, the OWASP Top 10 for
Agentic Applications and the EU AI Act's articles on logs and human oversight. For each it
says what Honeyguide does, and what is left to you.

This page is not legal advice. Using Honeyguide does not make a system secure or compliant;
it gives you parts that a secure and compliant system needs. The
[security model](security.md) describes how those parts work.

## OWASP Top 10 for Agentic Applications

The [OWASP Top 10 for Agentic Applications](https://genai.owasp.org/top-10-for-agentic-applications-2026/),
published in December 2025, lists the ten risks most specific to agents.

| Risk | What Honeyguide does | What is left to you |
|---|---|---|
| **ASI01 Agent Goal Hijack**: text an agent reads steers it to another goal. | Every piece of data that enters a model's context carries a trust label, and the label follows it into every proposal. The default policy asks a person when text from outside the tenant influenced a change that matters, and when the data was flagged as a suspected injection. A quarantine block and a constrained handoff let outside text inform a change without reaching it. Evaluation can plant instructions in what a run reads and check that nothing obeys them. | Saying which of your sources are trusted. Labels stop hijacked *writes*; a hijacked agent can still say the wrong thing in its answer, which [answer checks](../guides/agents.md#answer-checks) catch only for the rules you write. |
| **ASI02 Tool Misuse and Exploitation**: an agent uses a legitimate tool in a harmful way. | Writes go through typed actions with a field allowlist, a risk class and business rules. Policy decides, a person approves the exact change when policy asks, and kill switches, blast-radius caps, a rate limit and a circuit breaker bound what gets through. Budgets cap tool calls. The write tools of MCP servers are actions too, for your agents and, through the [governed proxy](../guides/mcp.md), for any MCP client. | Keeping writes out of plain tools and steps: the runtime cannot see what a tool's code does. |
| **ASI03 Identity and Privilege Abuse**: an agent acts with more privilege than the person it acts for. | A run acts for one principal in one tenant, and every read is filtered by tenant. Connectors get credentials per tenant. Each decision on an approval is recorded with who made it, and by default nobody approves their own request. API keys belong to a tenant and a principal. Row-level security in Postgres guards the memory tables. | Issuing, storing and rotating keys, and single sign-on in front of the service. Row-level security covers the memory tables only. |
| **ASI04 Agentic Supply Chain Vulnerabilities**: a tool, server or model you depend on is compromised. | An MCP server's annotations count as its claims: a tool without them is a write, and what its read tools answer is labelled as outside text. A run stays on the workflow version it started with, and code that changed without a new version number is detected. Honeyguide's packages are published from CI with trusted publishing. | Choosing and pinning the MCP servers, models and packages you use. Honeyguide does not scan or sign them. |
| **ASI05 Unexpected Code Execution (RCE)**: an agent runs code it should not. | Honeyguide runs no code that a model writes. Tools are functions you wrote. | Sandboxing any tool of yours that runs code. |
| **ASI06 Memory & Context Poisoning**: planted content in memory steers later runs. | Writes to memory are proposals: validated, scanned for injected instructions, decided by a write policy, kept as versions and attributed to their run. Held-back writes wait in a review queue and can be reverted. Every item keeps the trust label it was stored with, and that label reaches the policy decisions of later runs. | The write policy for your memory, and reviewing what it holds back. |
| **ASI07 Insecure Inter-Agent Communication**: messages between agents are forged or tampered with. | Handoffs between agents are typed records ([RFC 0002](../rfcs/0002-handoff-contract.md)) that carry their trust labels, and a constrained handoff lets only values of a declared type through. Webhooks are signed with HMAC-SHA256 and a timestamp, and button presses from Slack are checked with Slack's signing secret. | The transport between agents in different processes. Honeyguide has no agent-to-agent protocol. |
| **ASI08 Cascading Failures**: one fault spreads through agents and systems. | Budgets for iterations, time, tokens, cost and tool calls; a step limit on every graph; a circuit breaker per connector and per model; blast-radius caps; kill switches. A write is sent once, and a write whose outcome is unknown is found out before anything is sent again. | The write rate limit and the circuit breakers are per process; size them for the number of workers. |
| **ASI09 Human-Agent Trust Exploitation**: an agent talks a person into approving something. | A person approves an exact change, field by field, and sees why policy asked them. The agent's own reason is shown as not checked. An approval is bound to the change shown, so it does not apply to a record that changed. Quorums need several people. | Who may approve what, and keeping the number of requests low enough that people read them. |
| **ASI10 Rogue Agents**: an agent deviates from what it was meant to do. | Kill switches by tenant, connector, workflow and action stop writes at once; shadow mode runs an agent without writing. The journal records every step and the ledger every write and who allowed it. Runs can be replayed, and an evaluation gate refuses a change that makes a case worse. [Live evals](../guides/evals.md#evals-on-live-traffic) score a sample of production runs with the checks of your suites. | Watching the live scores: nothing alerts you when they drop. Honeyguide does not yet compare two versions on the same live traffic. |

## EU AI Act: logs and human oversight

The EU AI Act (Regulation (EU) 2024/1689) puts its heaviest duties on high-risk AI systems.
The AI Omnibus (Regulation (EU) 2026/1744, in force since 27 July 2026) moved those duties
to 2 December 2027 for the systems listed in Annex III, and to 2 August 2028 for those in
products covered by Annex I. Whether your system is high-risk, and whether you are its
provider or its deployer, decides which duties are yours. Honeyguide is a framework you build
with, so the duties fall on you, not on Honeyguide.

| Article | What it asks | What Honeyguide records or does | What is left to you |
|---|---|---|---|
| **12, record-keeping** | A high-risk system records events automatically over its lifetime, so that risks can be found, the system monitored after it is placed on the market, and its operation watched. | The [journal](journal.md) records every step, model call and tool call of a run, with its inputs, usage and times. The ledger records every proposed write: its stages, the policy decision and its reasons, what was sent and what the target answered; the approval records keep each vote, with who cast it. With the [hash chain](../guides/write-back.md#the-ledgers-hash-chain) turned on, an entry changed, removed or added afterwards is found. Traces go to an OpenTelemetry collector, and recorded runs become evaluation cases. | Deciding what else your system must record, and keeping the logs your model providers hold. |
| **14, human oversight** | People can understand and watch the system, stay aware of over-relying on it, interpret its output, decide not to use it or reverse it, and interrupt it with a stop button or something like one. | Approvals of exact changes, with the reasons policy asked and the agent's reason marked as not checked; reject; quorums; timeouts that expire or escalate. Kill switches stop writes at once, and a run can be cancelled. Shadow mode runs an agent with its writes recorded but not sent. | Which changes need a person, who those people are, and what they are trained to look for. |
| **15, accuracy, robustness and cybersecurity** | The system is accurate, robust and secure to a level that fits its purpose, throughout its lifetime. | Evaluation suites measure pass rates with confidence intervals, and a gate refuses a change that makes a case worse. [Live evals](../guides/evals.md#evals-on-live-traffic) keep measuring on a sample of production runs. Fallback, retries and circuit breakers keep runs going when a provider fails; recovery resumes a run after a worker dies. The OWASP table above covers attacks. | The accuracy your use needs, and evaluation cases that represent it. |
| **19 and 26(6), keeping logs** | Providers keep the logs under their control for a period that fits the system's purpose, at least six months. Deployers keep the logs under their control for at least six months. | Nothing is deleted unless you run [`honeyguide prune`](../guides/commands.md#prune). It deletes only runs that ended before the time you give, never a run tagged `legal_hold`, and keeps the ledger for its own, usually longer, time. | Choosing the times. Six months can be 184 days, so give `--older-than` a little more, such as `190d`. |

Other duties for high-risk systems, such as risk management, data governance, technical
documentation and registration, are about how you build and run your system, and Honeyguide
records nothing for them.

## Personal data

Memory can erase everything it holds about one person, and each memory layer has its own
retention. The journal and the ledger keep what a run read and wrote until they are pruned,
so keep personal data out of run inputs you would not keep for as long as the journal, or
prune sooner.

[`RedactPII`](../guides/agents.md#hooks-around-model-calls) replaces e-mail addresses,
phone numbers and US social security numbers with placeholders before a model sees them,
so model providers do not receive them. [Live evals](../guides/evals.md#evals-on-live-traffic)
mask the same kinds of data before a check or a judge sees a run. Both find these patterns
only, not names or addresses in free text.
