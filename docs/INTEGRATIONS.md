# Workbench provider integrations

Use Workbench integrations to obtain proposal-only contributions from Codex,
Claude, Gemini or an explicitly configured Grok-compatible command. Workbench
keeps approval, mutation, execution, acceptance and proof authority. The
integration doctor performs only the existing bounded readiness probes and does
not generate a proposal, expose credentials or modify the repository.

Start here:

```bash
./ai integrate doctor
./ai integrate discover --json
./ai integrate onboard codex
./ai integrate pack export codex
./ai integrate guide codex
./ai integrate prompt builder codex
./ai integrate skills
./ai mission instructions codex
./ai mission provider-command <mission-id> --json
```

`PASS` means the observed check is ready. `WARNING` means an optional evidence
or guidance dependency is incomplete but provider use may still be possible.
`NOT_READY` means installation, configuration or authentication is incomplete.
`POLICY_STOP` means the proposal-only or handoff boundary could not be proven;
do not invoke that provider through Workbench until the contract is repaired.
A `NOT_READY` provider does not block provider-free Workbench commands or a
different provider whose own checks pass.

Every onboarding report also exposes the universal mission path: executable
and bridge facts, runtime identity, readiness, available builder/reviewer/
recovery/handoff roles, instructions/model-pack/ingest commands, forbidden
actions and explicit manual/native choices. When native readiness is
`NOT_READY`, use `./ai mission instructions <provider>` plus prompt/file ingest;
Workbench never silently falls back. See [Universal Model Access](MODEL_ACCESS.md).
`./ai mission next [mission-id]` resolves the latest mission when the ID is
omitted and projects one state-specific operator action. `provider-command`
creates/reuses the grounded pack and reports selected provider, readiness,
native/manual mode, pack/response paths, authority restrictions and the exact
following Workbench command. For Codex and Claude it does not invoke a
provider; the operator runs the printed shell command then ingests. A ready
Grok runtime receives `./ai mission invoke <mission-id>` — one
Workbench-managed Grok Build headless turn that extracts outer JSON `text`,
validates, and ingests. Gemini and custom providers use explicit manual
prompt/file mode until an exact native launcher is added.

For the v0.4.0 checkpoint, readiness remains an environment fact, not a release
claim: Codex and Claude can report `PASS`; the Gemini executable may be absent;
and the Grok bridge may be unconfigured. Run the doctor and discovery commands
on the actual machine rather than copying another machine's readiness result.

## Discovery and portable packs

Discovery composes the existing runtime profile, bounded readiness probe,
benchmark foundation and grounded handoff identity. It reports executable,
configuration, bridge, readiness, authority and portable-pack compatibility
without invoking a coding proposal, installing software or modifying the
repository:

```bash
./ai integrate discover [codex|claude|gemini|grok] [--json]
./ai integrate onboard <provider-id> [--json]
```

Registered providers receive an exact onboarding path. An unregistered
canonical provider ID receives `NOT_READY` plus the steps required to add one
adapter to the existing gateway/runtime contract; Workbench does not invent
capabilities or silently fall back to another provider.

A portable integration pack is deterministic JSON written to stdout. It
contains provider/runtime identity, declared capabilities, proposal-only
authority, benchmark/routing/handoff compatibility, portable discovery
metadata and a canonical SHA-256 digest. It contains no executable path,
configuration value or credential and exporting or validating it performs no
readiness probe or repository mutation:

```bash
./ai integrate pack export codex > codex-pack.json
./ai integrate pack validate codex-pack.json
./ai integrate pack export codex | ./ai integrate pack validate -
```

Validation rejects malformed or unsupported schemas, identity/runtime drift,
authority expansion, sensitive fields, incompatible routing/handoff metadata
and digest mismatch with `POLICY_STOP`. Pack metadata cannot register or invoke
a provider by itself.

## Codex

Install the Codex CLI through its supported distribution, ensure `codex` is on
`PATH`, and complete the CLI's own login flow. Workbench checks `codex
--version` and `codex login status` with bounded output. It invokes proposals
only through an ephemeral read-only sandbox.

```bash
./ai integrate doctor codex
./ai provider runtime profile codex
./ai provider runtime probe codex
```

## Claude

Install Claude Code through its supported distribution, ensure `claude` is on
`PATH`, and complete the CLI's own authentication flow. Workbench checks
`claude --version` and `claude auth status` through the existing bounded probe.
Proposal calls use plan permission mode, no session persistence and read-only
tools.

```bash
./ai integrate doctor claude
./ai provider runtime profile claude
./ai provider runtime probe claude
```

## Gemini

Install Gemini CLI through its supported distribution, ensure `gemini` is on
`PATH`, and complete its supported authentication flow. The existing readiness
probe uses a bounded headless request inside an isolated home with an
adapter-owned deny-all tool policy. If system policy makes that supplemental
policy non-authoritative, Workbench stops instead of weakening the boundary.

```bash
./ai integrate doctor gemini
./ai provider runtime profile gemini
./ai provider runtime probe gemini
```

## Grok

Native mission delivery uses the factual Grok Build CLI (`grok`) with
`--prompt-file`, `--output-format json`, disabled mutation tools and optional
`--no-auto-update`. Configure the executable through
`WORKBENCH_GROK_RUNTIME_EXECUTABLE`. The doctor reports only whether this
variable is set; it never prints the value. Authentication remains Grok's
concern. Outer Grok JSON must place exactly one Workbench model-response
object in the `text` field; Workbench extracts it, recomputes `result_digest`,
validates identity/scope/authority, then ingests. Factual metrics (tokens,
cost, session/request IDs) are retained without projecting `thought` into
human reports. Manual prompt/file mode stays explicit.

```bash
export WORKBENCH_GROK_RUNTIME_EXECUTABLE=/path/to/grok
./ai integrate doctor grok
./ai provider runtime profile grok
./ai provider runtime probe grok
./ai mission start "<goal>" --provider grok --allow <path> --accept "<command>"
./ai mission provider-command <mission-id>
./ai mission invoke <mission-id>
./ai mission resume <mission-id>
./ai mission report <mission-id>
```

## Troubleshooting

- `executable_presence: NOT_READY`: install the named CLI or correct `PATH`; for
  Grok, set `WORKBENCH_GROK_RUNTIME_EXECUTABLE` to an executable bridge.
- `runtime_readiness: NOT_READY`: use the provider's supported login flow, then
  rerun the provider-specific doctor. Do not paste tokens into Workbench output.
- `routing_evidence: WARNING`: restore the checked-in capability benchmark
  suite before automatic evidence-driven routing. The doctor never fabricates a
  benchmark result.
- `proposal_only_authority: POLICY_STOP`: stop provider use and repair the
  runtime profile or adapter policy. Do not bypass the gate with direct shell
  execution.
- `handoff_compatibility: POLICY_STOP`: repair provider identity/runtime linkage
  before transferring context. A handoff never grants invocation or mutation.

For a ready provider, generate the appropriate reusable prompt, create or
validate routing evidence with the existing benchmark commands when routing is
needed, and use the canonical provider/Fusion workflow. Provider output remains
untrusted proposal data until human approval and deterministic verification.

The P20.2 live machine observed Codex and Claude `PASS`; Gemini and Grok
discovery were `NOT_READY`. Those are factual machine-local records, not
portable readiness claims. The operator used Codex explicitly; no provider
switch occurred and no second provider was invoked.
