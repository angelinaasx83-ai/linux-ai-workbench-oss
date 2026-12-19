# Migrating from V3 to v0.4.0

> Historical upstream design/capability notes. Private Git history and retained evidence are excluded; results below are not fresh public-release measurements.

V4 extends the completed V3 Workbench without replacing its TaskSpec, Workflow,
proposal approval, execution, acceptance, proof, session, Git, or repository
Memory contracts. Repository history contains no `v0.3.x` release tag, so this
guide applies to V3-era checkouts as well as environments described as v0.3.x.

## Upgrade an existing clone

Start only from a clean canonical `main`. Use the existing safe upgrade path:

```text
./ai upgrade
```

The command permits only a verified-origin fast-forward. It does not stash,
reset, clean, roll back, or configure providers. The v0.4.0 release version is
represented by the repository's annotated Git tag convention; no parallel
VERSION file is introduced.

Existing provider-free commands and artifacts remain compatible, including
`task`, `workflow`, proposal preview/approval, proof verification, repository
context/handoff, sessions, skills, project workflows, roles, operations, and
prior `.workbench` evidence.

## New V4 command groups

V4 adds these public workflows over the existing bounded contracts:

```text
./ai provider runtime {profile|probe} [codex|claude|gemini|grok]
./ai provider runtime run <request.json|->
./ai provider capability-benchmark <request.json|->
./ai provider route <request.json|->
./ai provider handoff <request.json|->

./ai develop goal <contract.json|->
./ai develop start <contract.json|-> <approval-digest>
./ai develop continue <session-id>
./ai develop plan <goal-plan.json|->
./ai develop run <goal-plan.json|-> <approval-digest>
./ai develop resume <controller-id>
./ai develop recovery {plan|run|resume|status} ...

./ai integrate doctor [codex|claude|gemini|grok] [--json]
./ai integrate discover [codex|claude|gemini|grok] [--json]
./ai integrate onboard <provider-id> [--json]
./ai integrate pack export <codex|claude|gemini|grok>
./ai integrate pack validate <pack.json|->

./ai benchmark fusion list [--json]
./ai benchmark fusion run <scenario|file>
./ai benchmark fusion compare <agent-result.json> <fusion-result.json>
./ai benchmark fusion report <comparison.json>
```

Use `./ai help` for exact argument forms and `./ai capabilities` for the live
repository projection.

## Provider readiness and onboarding

Inspect the current machine without invoking a proposal or exposing secrets:

```text
./ai integrate doctor
./ai integrate discover --json
./ai integrate onboard codex
```

`PASS` is factual readiness for the observed check. `WARNING` identifies
incomplete optional evidence. `NOT_READY` means that provider needs installation,
configuration, or authentication; it does not block the Workbench core or a
different ready provider. `POLICY_STOP` means the authority or compatibility
boundary was not proven and must not be bypassed.

Codex and Claude can be `PASS` when their CLIs and authentication are ready.
Gemini may be `NOT_READY` because its executable is absent. Grok may be
`NOT_READY` because no compatible bridge is configured. These are machine facts,
not provider rankings or silent fallback instructions.

Portable packs transfer non-secret provider identity, runtime, capability, and
compatibility metadata:

```text
./ai integrate pack export codex > codex-pack.json
./ai integrate pack validate codex-pack.json
```

Packs omit credentials and machine-specific executable paths. Validation does
not install, register, invoke, or authorize a provider.

## Fusion benchmarks and authority

Follow [FUSION_BENCHMARKS.md](FUSION_BENCHMARKS.md) to prepare exact-HEAD
`agent_alone` and `fusion` worktrees and compare factual result artifacts. The
benchmark never auto-invokes a provider, merges, cleans up, commits, or pushes.

The v0.4.0 checkpoint records bounded offline dogfood PASS. Live provider
amplification was not run; tokens and resume time are `not_measured`, and
provider cost is `unavailable`. No score or missing measurement is invented.

Provider output remains untrusted proposal data throughout V4. The human
objective and approval boundary remain authoritative, and Workbench remains the
only execution, mutation, acceptance, evidence, and proof authority.
