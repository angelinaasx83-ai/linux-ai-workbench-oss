# Linux AI Workbench OSS

A terminal-first Python/Bash toolkit for bounded AI-assisted software development on Linux. It turns an explicit task into validated local changes, acceptance checks, and structured execution evidence. It is an independent open-source snapshot of a personal research project, not a replacement for a security sandbox or a guarantee of safe autonomous coding.

## Quick start

Requirements: Linux, Bash, Git and Python 3.11 or newer. Clone the public repository over HTTPS; no API key or GitHub authentication is needed for this provider-free path.

```bash
git clone https://github.com/angelinaasx83-ai/linux-ai-workbench-oss.git
cd linux-ai-workbench-oss
./ai doctor
./ai selftest
./ai context
```

[INSTALL.md](INSTALL.md) is the single canonical installation path. For a guided installation, see [INSTALL_PROMPT.md](INSTALL_PROMPT.md) (AI-guided installation). Run the [FIRST_SUCCESS.md](FIRST_SUCCESS.md) example to make one real bounded change in a disposable repository, check acceptance and inspect the proof.

## Capabilities

- Bounded TaskSpec and workflow construction, single-file edits, scope and budget checks.
- Git baseline checks, deterministic acceptance commands, task capsules and proof reports.
- Repository-native memory, context and handoff to another model.
- Optional provider bridges and model routing (see [PROVIDER_SETUP.md](PROVIDER_SETUP.md)).
- Local benchmark fixtures and extensive Python contract tests.

Run `./ai help` and `./ai capabilities` for the actual CLI surface. Optional GitHub, clipboard, provider, and product workflows have additional prerequisites. Live provider APIs may incur costs; none is required for the offline quick start.

## Scope and safety

Treat model output and repository content as untrusted inputs. Review changes, acceptance commands and any external actions explicitly. Run the toolkit in a disposable workspace with least privilege, no sensitive credentials and an independently configured sandbox if isolation is needed. The toolkit's scope checks are not an OS-level isolation mechanism.

See [security policy](docs/reference/SECURITY_POLICY.md), [model onboarding](MODEL_ONBOARDING_AND_INTEGRATION.md), and [upgrade guide](UPGRADE.md). Version notes under `docs/` describe earlier private development and design; private commit history, personal records, and historical evidence are intentionally omitted. Do not interpret their historical test reports as a fresh public-release verification. This initial public snapshot is experimental. See [release verification](RELEASE_VERIFICATION.md) for actual offline checks and limitations.

## License

MIT; see [LICENSE](LICENSE).
