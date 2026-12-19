# Initial OSS snapshot — verification

Date: 2026-12-20

This independent release snapshot excludes private repository history, internal archive documents, personal references, and local runtime evidence. Public installation uses the exact HTTPS repository URL.

## Offline evidence

- 68 standalone Python test scripts and four separate CLI/memory checks were executed with Python 3.12 on Linux, using isolated temporary HOME directories, no provider credentials, local-only Git transport and a process filter denying outbound connections.
- Initial final-suite execution: 67/68 test scripts and 4/4 smoke checks passed. One timing-sensitive Codex adapter test failed because a short-lived child did not create its PID file under concurrent load; the unchanged test script passed 14/14 checks when rerun separately. This is a known timing-sensitive test, not evidence of live Codex integration.
- Doctor, selftest, context, and project Memory contract checks passed.
- Strict provider-edit validation and protected Memory rejection were preserved. Legacy test fixtures were aligned to the existing contract, rather than weakening the runtime.
- Static scan for common credential patterns and known personal identifiers found no matches in the candidate. This scan is not a comprehensive security audit or a guarantee of absence of all sensitive data.

## Not verified

Live provider calls, actual authenticated GitHub operations performed by Workbench, performance/amplification claims, fresh installations on other Linux distributions, and hostile-input security beyond the included tests were not independently exercised. Workbench does not provide an OS sandbox. Review and authorize actions; use isolated workspaces.

The code is supplied under MIT, without warranty.
