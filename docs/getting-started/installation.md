# Installation

**Goal:** Honeyguide installed in a virtual environment, with the examples next to it.
**Target time:** 2 minutes.

## What you need

- Python 3.11 or newer
- [uv](https://docs.astral.sh/uv/)
- git

Honeyguide is tested on Linux, on Python 3.11 and 3.13.

## Install from the repository { #install }

The packages are not on PyPI yet. Install Honeyguide from the repository:

```bash
git clone https://github.com/agncrow/honeyguide.git
cd honeyguide
uv sync
```

`uv sync` creates a virtual environment in `.venv` and installs every Honeyguide package
into it in editable mode, together with the Postgres driver, the Cedar policy engine and
the client library for the Claude API. Run the commands of this documentation from the
repository root.

## Check it

```bash
uv run honeyguide --version
```

```text
honeyguide, version 0.1.0
```

## What was installed

Honeyguide is seven packages that share the namespace `honeyguide`:

| Package | Import | What it holds |
|---|---|---|
| `honeyguide-core` | `honeyguide.core` | Graphs, state, agents, tools, steps and the journal's records |
| `honeyguide-runtime` | `honeyguide.runtime` | Durable execution, workers, schedules, traces and replay |
| `honeyguide-actions` | `honeyguide.actions` | Governed writes to systems of record |
| `honeyguide-context` | `honeyguide.context` | Memory and retrieval |
| `honeyguide-routing` | `honeyguide.routing` | The model router and the provider adapters |
| `honeyguide-evals` | `honeyguide.evals` | Eval suites, gates and the pages that show traces |
| `honeyguide` | `honeyguide.cli` | All of the above, and the `honeyguide` command |

## Install into a project of your own { #own-project }

Honeyguide is not on PyPI yet, so `pip install honeyguide` on its own finds nothing.
Build the wheels from the clone, then install from the folder they are in:

```bash
uv build --all-packages --out-dir dist
pip install --find-links dist "honeyguide[postgres]==0.1.0"
```

`--find-links` lets pip take the Honeyguide packages from `dist`. Their own
dependencies, such as pydantic and httpx, still come from PyPI. The build also writes
the wheel of the reference application, which you can leave out. The release workflow
attaches the same wheels to each release on the
[releases page](https://github.com/agncrow/honeyguide/releases); downloaded into a
folder, they install the same way.

Every `pip install` on these pages assumes this: add `--find-links` with your folder
until the packages are on PyPI.

## Extras { #extras }

| Extra of `honeyguide` | What it installs | Needed for |
|---|---|---|
| `postgres` | The asyncpg driver | A Postgres database |
| `cedar` | The Cedar policy engine | Policies written in Cedar |
| `anthropic` | The `anthropic` client library | Claude, through `AnthropicProvider` or a model named `anthropic:...` |
| `all` | The three above | |

OpenAI and other servers that speak the OpenAI chat format need no extra. Routing
configuration in YAML needs the `yaml` extra of `honeyguide-routing`. `uv sync` in the
repository installs all of them.

## Next

[Five-minute quickstart](quickstart.md): run a first workflow.
