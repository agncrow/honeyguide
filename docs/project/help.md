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

## License

Honeyguide is available under either the MIT license or the Apache License 2.0, at your
choice. Both texts are in the repository:
[LICENSE-MIT](https://github.com/agncrow/honeyguide/blob/main/LICENSE-MIT) and
[LICENSE-APACHE](https://github.com/agncrow/honeyguide/blob/main/LICENSE-APACHE).
