# Security policy

## Supported versions

Honeyguide is pre-1.0. Security fixes are made on the latest released `0.x` version only.

## Reporting a vulnerability

Please **do not open a public issue** for a security problem.

Report it privately through GitHub: open the repository's **Security** tab and choose
**Report a vulnerability** (<https://github.com/vsriram/honeyguide/security/advisories/new>).
If that is not available to you, contact the maintainer through their GitHub profile
(<https://github.com/vsriram>) and ask for a private channel, without including details
of the problem in the first message.

Please include:

- the version or commit you tested,
- what an attacker can do and what they need in order to do it,
- a minimal reproduction if you have one.

You can expect an acknowledgement within a week. Once a fix is ready, a release and a
security advisory are published together, and you are credited unless you prefer otherwise.

## Scope

Honeyguide makes specific safety claims, and reports against them are especially welcome:

- **Tenant isolation.** One tenant reading or changing another tenant's runs, memory or
  ledger entries.
- **Identity.** Any way for model output, a handoff, a tool result or retrieved content to
  change the tenant or principal a run acts for.
- **Write-back.** A write that bypasses validation, policy, approval or the kill switch;
  an approval that stays valid after the record changed; a duplicate write after a crash
  or retry.
- **Provenance.** Untrusted content influencing an action without its label reaching policy.
- **Secrets.** Credentials appearing in exported traces despite redaction.

Things that are out of scope: prompt injection that causes a model to *say* something
wrong without causing an action (the framework assumes models can be manipulated and
contains what they can *do*), denial of service by a tenant against its own quota, and
vulnerabilities in third-party model providers or connectors' target systems.
