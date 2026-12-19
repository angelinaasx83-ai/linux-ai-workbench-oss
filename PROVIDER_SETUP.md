# Optional provider setup

Linux AI Workbench registers two optional provider adapters: Codex CLI with
provider id `codex`, and Claude Code CLI with provider id `claude`. Codex remains
the default when an agent request omits the `"provider"` field.

The core Workbench does not require Codex. It also does not require Claude Code.
Commands such as `doctor`, `selftest`, `task`, `workflow`, `context` and
`handoff` remain available without either provider.

## Shared boundary

Both adapters are used only through the provider-neutral gateway to propose a
bounded workflow for:

```text
./ai agent plan
./ai agent execute
./ai agent execute-retry
```

Provider output remains untrusted proposal data. Workbench validation,
TaskSpec execution, acceptance, evidence and proof remain deterministic. The
gateway checks provider availability, authentication/readiness and declared
capabilities before invocation. A provider proposal then enters the existing
Workbench validation and execution path; it never grants execution permission.

Agent request JSON may explicitly select either adapter:

```json
{"objective":"Describe the bounded change.","repository":"/absolute/repository","provider":"codex"}
```

```json
{"objective":"Describe the bounded change.","repository":"/absolute/repository","provider":"claude"}
```

Unknown provider identifiers and unsupported requested capabilities fail
closed before adapter invocation.

## Codex CLI (optional)

### Install Codex CLI

Check first:

```bash
command -v codex
codex --version
```

When Codex is absent, install it through the official OpenAI-supported method:

```bash
npm install -g @openai/codex
```

Do not use `sudo` as a shortcut. If the global npm location is not writable,
stop and configure a user-owned Node/npm installation through the normal
trusted setup for the operating system.

### Authenticate Codex separately

Installation does not authenticate Codex. Start its supported sign-in flow
only when you choose to configure this optional provider:

```bash
codex --login
```

The Workbench adapter never starts login. Codex manages its authentication
outside the Workbench repository.

### Codex invocation boundary

The production invocation remains non-interactive, ephemeral and read-only:

```text
codex exec --ephemeral --sandbox read-only
```

## Claude Code (optional)

Claude Code is optional and is not installed by Linux AI Workbench. This
document does not claim that it is installed or authenticated on the current
machine.

### Install Claude Code

Check first:

```bash
command -v claude
claude --version
```

If it is absent and you choose this provider, follow Anthropic's current
[Claude Code installation guide](https://code.claude.com/docs/en/quickstart).
The official native Linux installer currently documented by Anthropic is:

```bash
curl -fsSL https://claude.ai/install.sh | bash
```

Review the official instructions before running a network installer. The
Workbench never installs or updates Claude Code.

### Authenticate Claude Code separately

Installation does not authenticate Claude Code. Start the documented login
flow only when you choose to configure it:

```bash
claude auth login
```

Check readiness without displaying or copying authentication data:

```bash
claude auth status >/dev/null
```

The adapter runs `claude auth status` with stdout and stderr suppressed. It
never initiates login and never reads credential files, API keys or tokens.

### Claude Code invocation boundary

The adapter follows Anthropic's documented
[non-interactive CLI](https://code.claude.com/docs/en/headless) and
[CLI flags](https://code.claude.com/docs/en/cli-reference): print mode,
deterministic JSON structured output, at most three agentic turns, plan
permission mode, read-only discovery tools, no session persistence and no MCP
servers. It never uses `--dangerously-skip-permissions`. Provider stderr is
suppressed and cannot enter normal Workbench machine output.

## Verify provider readiness

Provider status does not make a paid planning request. Check the default Codex
adapter with:

```bash
./ai provider status
```

Check either provider and one requested capability with stable JSON:

```bash
./ai provider status codex --capability bounded_workflow_proposal --json
./ai provider status claude --capability bounded_workflow_proposal --json
```

Status distinguishes executable unavailable, executable available but version
or authentication status unknown, not authenticated, ready, and requested
capability supported or unsupported. A non-zero exit means that selected
provider/capability is not ready. Core Workbench health remains independent:

```bash
./ai doctor
```

Do not paste passwords, API keys, access tokens, refresh tokens, private keys or
credential-file contents into this repository or an AI chat.
