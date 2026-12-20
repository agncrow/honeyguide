# Contributing

Thank you for your interest in Honeyguide.

## Pull requests are not accepted at this time

Honeyguide is in an early stage and its interfaces are still moving. To keep the design
coherent while that settles, **outside pull requests are not accepted for now**. Pull
requests opened by people who are not collaborators on this repository are closed
automatically with a pointer to this page.

If you would like to contribute code, please get in touch first:

1. Open an issue titled "Request for pull request access" and describe what you would
   like to work on, or
2. Contact the maintainer through their GitHub profile: <https://github.com/vsriram>.

If the maintainer agrees, you will be added as a collaborator and your pull requests will
be reviewed like any other.

## What is welcome right now

- **Bug reports.** Open an issue with the version, the database (Postgres or SQLite), a
  minimal reproduction, and the trace of the run if you have one
  (`honeyguide trace export <run_id> -o run.json --redact` writes it with passwords, keys
  and tokens masked; read it before you attach it).
- **Feature requests.** Open an issue that describes the problem you want to solve, and
  the code you would like to be able to write.
- **Design feedback.** The RFCs in `docs/rfcs/` describe the contracts the framework is
  built on. Comments on them are useful, especially from people running agents in production.
- **Questions.** Open an issue. There is no chat channel yet.

Security problems should not be reported in public issues. See [SECURITY.md](SECURITY.md).

## For collaborators: working on the code

Honeyguide is a [uv](https://docs.astral.sh/uv/) workspace. You need Python 3.11 or newer,
uv, and Docker (for Postgres).

```bash
uv sync --all-groups          # install every package in editable mode, plus dev tools
docker compose up -d postgres # Postgres 16 with pgvector on localhost:5432
export HONEYGUIDE_TEST_PG_DSN=postgresql://honeyguide:honeyguide@localhost:5432/honeyguide

make lint       # ruff check + ruff format --check
make typecheck  # mypy --strict
make test       # the whole suite; Postgres tests are skipped if the DSN is not set
make eval-gate  # the evaluation gate CI runs
make docs       # build the documentation site
```

The tests in `tests/live` call the real model APIs and a Salesforce sandbox. They are
skipped unless `HONEYGUIDE_LIVE_TESTS=1` and the service's keys are set. The docstrings of
`tests/live/test_live_models.py` and `tests/live/test_live_salesforce.py` list the keys,
and the Live APIs workflow runs them every night with the repository's secrets.

The documentation site has a version per release and one for `main`, published with
[mike](https://github.com/jimporter/mike) by the Docs workflow. A push to `main` updates
`dev`, and a release `vX.Y.Z` updates `X.Y` and makes it `latest`, the version the site
opens with, once the Release workflow has uploaded the packages. To look at the versions locally, run
`uv run --with mike mike serve` after a `mike deploy` of your own. To publish the
documentation of an earlier commit or tag, run the Docs workflow by hand with its `ref`,
`version` and `latest` inputs.

Rules of the road:

- Every change needs tests. Durability and write-back changes need a crash or fault
  injection test, not only a unit test.
- Public contracts (actions, handoffs, workflow state, the trace format) change through an
  RFC in `docs/rfcs/`.
- The test suite must pass on both SQLite and Postgres.
- Keep each package installable on its own. `honeyguide-core` must not import the others.
