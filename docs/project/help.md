# Help and contributing

## Questions, bugs and feature requests

All three go into [GitHub issues](https://github.com/agncrow/honeyguide/issues/new/choose).
There is no chat channel yet.

- **A bug.** Use the bug report form: the version, the database (Postgres or SQLite), a
  minimal reproduction, and the trace of the run if you have one.
  `honeyguide trace export <run id> -o run.json --redact` writes it with passwords, keys
  and tokens masked. Read the file before you attach it, because a trace holds what the
  run read and wrote.
- **A feature request.** Use the feature request form. Describe the problem you want to
  solve and the code you would like to be able to write.
- **A question.** Open a blank issue.

A security problem does not belong in a public issue. Report it privately, as
[SECURITY.md](https://github.com/agncrow/honeyguide/blob/main/SECURITY.md) describes.

## Pull requests

Honeyguide is at an early stage and its interfaces are still moving, so **outside pull
requests are not accepted for now**. Pull requests from people who are not collaborators
on the repository are closed automatically, with a pointer to the contributing guide.

If you would like to contribute code, get in touch first: open an issue with the form
"Request for pull request access" and describe what you would like to work on, or contact
the maintainer through their [GitHub profile](https://github.com/vsriram). Collaborators
find how to set up the repository, run the checks and propose changes to a contract in
[CONTRIBUTING.md](https://github.com/agncrow/honeyguide/blob/main/CONTRIBUTING.md).

## Live tests { #live-tests }

The test suite answers for the model providers and Salesforce with recordings and stand-ins,
so it runs without keys. A separate set of tests in `tests/live` sends the same requests to
the real services, to catch a provider that changed its API. They spend a little money and
run only when asked, each provider only when its key is set:

```bash
HONEYGUIDE_LIVE_TESTS=1 ANTHROPIC_API_KEY=... uv run pytest -m live tests/live -v
```

| Service | What the tests need |
|---|---|
| Claude API, also behind a LangChain agent with a tool in `SafeActions` | `ANTHROPIC_API_KEY` |
| OpenAI | `OPENAI_API_KEY` |
| Gemini, through its OpenAI-compatible endpoint | `GEMINI_API_KEY` |
| Claude in Amazon Bedrock | An Amazon Bedrock API key in `AWS_BEARER_TOKEN_BEDROCK` |
| A Salesforce sandbox | `SALESFORCE_DOMAIN`, `SALESFORCE_CLIENT_ID` and `SALESFORCE_CLIENT_SECRET`, and an org set up as the docstring of `tests/live/test_live_salesforce.py` describes. The tests create Leads and delete them again, so never point them at production. |

The models they use are named in variables such as `HONEYGUIDE_LIVE_ANTHROPIC_MODEL`; the
docstring of `tests/live/test_live_models.py` lists them with their defaults. The
repository's Live APIs workflow runs these tests every night, for each service whose
secrets are set.

## License

Honeyguide is available under either the MIT license or the Apache License 2.0, at your
choice. Both texts are in the repository:
[LICENSE-MIT](https://github.com/agncrow/honeyguide/blob/main/LICENSE-MIT) and
[LICENSE-APACHE](https://github.com/agncrow/honeyguide/blob/main/LICENSE-APACHE).
