# Install Linux AI Workbench

This is the single canonical fresh-installation path for the current Linux AI
Workbench repository. If the repository is already cloned, do not clone over
it; use [UPGRADE.md](UPGRADE.md) and `./ai upgrade` instead.

## Scope and support boundary

The current core installation expects:

- a Linux system with Bash;
- Git;
- Python 3.11 or newer;
- HTTPS access to the public repository.

The upstream project was developed on Kubuntu. The public edition is verified only in the environments documented for its release; fresh-system installation dogfood is planned for P5.6 (historical upstream milestone), so other distributions must be treated as unverified until that milestone passes.

The core `doctor`, `selftest`, task, workflow, context and handoff commands do
not require a Python virtual environment, `pip`, KDE clipboard integration or
Codex.

Do not silently install packages, use `sudo`, change Git history, or substitute
another repository URL. When a prerequisite is missing, stop and install it
through the operating system's normal trusted software-management process.

## 1. Check prerequisites

Run:

```bash
command -v bash git python3
git --version
python3 --version
```

All three commands must be found. Stop here if any command is missing.

The public HTTPS clone requires no GitHub authentication. This guide does not request, store or inspect private keys or credentials.

## 2. Clone the canonical repository

For a fresh installation:

```bash
mkdir -p "$HOME/projects"
cd "$HOME/projects"
git clone https://github.com/angelinaasx83-ai/linux-ai-workbench-oss.git
cd linux-ai-workbench-oss
```

The canonical local path is:

```text
~/projects/linux-ai-workbench-oss
```

Do not run the clone command over an existing directory. Existing installations
must use the bounded upgrade and recovery workflow in [UPGRADE.md](UPGRADE.md).

## 3. Verify repository identity

Run:

```bash
test "$(git branch --show-current)" = "main"
test "$(git remote get-url origin)" = \
  "https://github.com/angelinaasx83-ai/linux-ai-workbench-oss.git"
test -z "$(git status --short)"
test -x ./ai
```

No output means all identity checks passed. If a check fails, stop rather than
changing the remote, branch, permissions or worktree automatically.

## 4. Run the health check

Run:

```bash
./ai doctor
```

Continue only when the command exits successfully and ends with:

```text
READY: core Workbench foundation is healthy.
```

A missing optional integration may be reported separately, but a critical
failure blocks installation completion.

## 5. Prove the first real success

Run:

```bash
./ai selftest
```

The self-test uses an isolated temporary Git repository. It must exit with code
`0` and report:

```text
SELFTEST: PASS
```

This is the installation acceptance result. It proves a real bounded
TaskSpec build-and-run path without modifying the Workbench repository.

## 6. Confirm project context

Run:

```bash
./ai context
```

Confirm that it reports:

- the expected repository path;
- branch `main`;
- a clean worktree;
- `Memory contract: PASS`.

At this point the core Workbench installation is ready.

## 7. Complete the first bounded task

Continue with [FIRST_SUCCESS.md](FIRST_SUCCESS.md). Its canonical example uses
the existing provider-free task executor to make one bounded change in a new
temporary Git repository, run acceptance and create inspectable proof:

```bash
./examples/first-success/run.sh
```

The example must exit `0` and report `FIRST_SUCCESS: PASS`. It does not modify
the Linux AI Workbench repository and does not require Codex or credentials.

## Optional integrations

These are not prerequisites for the core installation:

- `codex` is required only for `./ai agent ...` commands. Provider and Codex
  configuration belongs to P5.3.
- KDE Klipper and `qdbus` are required only for clipboard commands such as
  `task build-paste`, `task execute-paste` and `task paste`.
- A Git remote is required for normal project synchronization, but runtime task
  execution does not automatically commit or push.

Do not treat an optional integration as configured until its dedicated check
passes.

## Completion contract

Installation is complete only when all of these are factual:

```text
canonical repository cloned
repository identity checks passed
./ai doctor exited 0
./ai selftest exited 0 and reported SELFTEST: PASS
./ai context reported Memory contract: PASS
worktree remained clean
```

For current commands after installation, run:

```bash
./ai help
./ai capabilities
./ai status
```
