# Installation

**Goal:** Honeyguide installed in a virtual environment, from PyPI or from the repository
with the examples next to it.
**Target time:** 2 minutes.

## What you need

- Python 3.11 or newer
- pip, or [uv](https://docs.astral.sh/uv/)
- git, to run the examples and tutorials

Honeyguide is tested on Linux, on Python 3.11 and 3.13.

## Install from PyPI { #pypi }

Honeyguide is on [PyPI](https://pypi.org/project/honeyguide/):

```bash
pip install honeyguide
```

That installs every Honeyguide package and the `honeyguide` command. Add an
[extra](#extras) for Postgres, Cedar or Claude, for example
`pip install "honeyguide[postgres]"`. With uv, `uv add honeyguide` adds it to a project.

Check it:

```bash
honeyguide --version
```

```text
honeyguide, version 0.2.0
```

## Install from the repository { #install }

The examples, the tutorials and the commands on these pages run from a clone of the
repository:

```bash
git clone https://github.com/agncrow/honeyguide.git
cd honeyguide
uv sync
```

`uv sync` creates a virtual environment in `.venv` and installs every Honeyguide package
into it in editable mode, together with the Postgres driver, the Cedar policy engine and
the client library for the Claude API. Run the commands of this documentation from the
repository root, with `uv run` in front:

```bash
uv run honeyguide --version
```

## What was installed

Honeyguide is seven packages that share the namespace `honeyguide`. Each is on PyPI, so a
project can also depend on only the parts it uses:

| Package | Import | What it holds |
|---|---|---|
| [`honeyguide-core`](https://pypi.org/project/honeyguide-core/) | `honeyguide.core` | Graphs, state, agents, tools, steps and the journal's records |
| [`honeyguide-runtime`](https://pypi.org/project/honeyguide-runtime/) | `honeyguide.runtime` | Durable execution, workers, schedules, traces and replay |
| [`honeyguide-actions`](https://pypi.org/project/honeyguide-actions/) | `honeyguide.actions` | Safe actions: governed writes to systems of record |
| [`honeyguide-context`](https://pypi.org/project/honeyguide-context/) | `honeyguide.context` | Memory and retrieval |
| [`honeyguide-routing`](https://pypi.org/project/honeyguide-routing/) | `honeyguide.routing` | The model router and the provider adapters |
| [`honeyguide-evals`](https://pypi.org/project/honeyguide-evals/) | `honeyguide.evals` | Eval suites, gates and the pages that show traces |
| [`honeyguide`](https://pypi.org/project/honeyguide/) | `honeyguide.cli` | All of the above, and the `honeyguide` command |

## In a project of your own { #own-project }

Add Honeyguide to your project's dependencies like any package from PyPI, with the
extras you need:

```bash
pip install "honeyguide[postgres]"
```

Before 1.0, a minor version may change public interfaces, so pin the version you
tested with, for example `honeyguide[postgres]==0.2.0`. Each
[release on GitHub](https://github.com/agncrow/honeyguide/releases) also has the wheels
and the source archives attached.

To start a project instead, [`honeyguide new`](../guides/commands.md#new) writes one to a
new folder: an agent, a durable workflow or a governed write, with tests that pass and a
README with the commands to run it. It is on `main`, for the next release.

```bash
honeyguide new refunds --template workflow
```

## Extras { #extras }

| Extra of `honeyguide` | What it installs | Needed for |
|---|---|---|
| `postgres` | The asyncpg driver | A Postgres database |
| `cedar` | The Cedar policy engine | Policies written in Cedar |
| `anthropic` | The `anthropic` client library | Claude, through `AnthropicProvider` or a model named `anthropic:...` |
| `bedrock` | The `anthropic` client library, with the AWS libraries | [Claude in Amazon Bedrock](../guides/real-models.md#claude-on-a-cloud-platform) |
| `vertex` | The `anthropic` client library, with Google's authentication library | [Claude on Vertex AI](../guides/real-models.md#claude-on-a-cloud-platform) |
| `mcp` | The MCP SDK | [MCP servers' tools and the governed proxy](../guides/mcp.md) |
| `server` | uvicorn | [`honeyguide serve`](../guides/server.md) |
| `all` | `postgres`, `cedar`, `anthropic`, `mcp` and `server` | |

OpenAI, Gemini and other servers that speak the OpenAI chat format need no extra. Routing
configuration in YAML needs the `yaml` extra of `honeyguide-routing`. `uv sync` in the
repository installs all but `bedrock` and `vertex`.

## Next

[Five-minute quickstart](quickstart.md): run a first workflow.
