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

## Install into a project of your own

Each release on GitHub has the wheels of the seven packages attached. Download them into
a folder and install from there:

```bash
pip install --find-links <folder> "honeyguide[postgres]==0.1.0"
```

The extras of the `honeyguide` package are `postgres` for the Postgres driver, `cedar`
for Cedar policies, `anthropic` for the Claude API, and `all` for the three together.

## Next

[Five-minute quickstart](quickstart.md): run a first workflow.
