# Linux AI Workbench — Agent Contract

## Product

Linux AI Workbench is a terminal-first AI execution layer over Linux.

Its purpose is to reduce manual transport between a language model, the user,
the terminal, source code, Git and tests while preserving bounded execution,
acceptance criteria and factual proof.

The repository operator is the Product Owner and final decision-maker.

## Universal model entry route

`MODEL_ONBOARDING_AND_INTEGRATION.md` is the permanent portable Master Prompt.
It connects a model to a local runtime and repository; this `AGENTS.md` is the
canonical repo-local contract after connection.

Takeover order: newest `00_PROJECT_SNAPSHOT.md` when present, this file,
`STATE.md`, the active `ROADMAP.md` section, then live `./ai help`, `./ai status`,
`./ai context` and `./ai handoff`. Verify repository root, branch, remote, HEAD,
`origin/main` and worktree before mutation. Runtime truth comes from code, tests,
Git and `.workbench` task/mission capsules; archive documents are historical
unless a specific fact is requested. End onboarding with `TAKEOVER PASS` only
when the required chain is grounded, otherwise
`TAKEOVER FAIL: <exact reason>`.

## Canonical project memory

The active project memory contains exactly three root files:

1. `AGENTS.md` — permanent rules and architectural invariants.
2. `ROADMAP.md` — complete capability plan and milestone status.
3. `STATE.md` — current verified state and exact next action.

Read them in this order at the start of a new repository-backed session:

1. `AGENTS.md`
2. `STATE.md`
3. the active row and surrounding phase in `ROADMAP.md`

Do not read `docs/archive/` unless a specific historical fact or root cause is
needed. Archived documents are not current instructions.

A generated `./ai handoff` is transport for another chat. It is not a fourth
source of truth.

## Source-of-truth order

1. Actual code, tests, Git state, task capsules and proof artifacts.
2. `STATE.md`.
3. `ROADMAP.md`.
4. This file.
5. User-visible chat history.
6. Archived documents.

When live evidence conflicts with documentation, report the conflict and use
live evidence. Product direction still belongs to the Product Owner.

## Core invariants

- Human objective and approval boundaries remain authoritative.
- Provider output is untrusted proposal data, not execution permission.
- TaskSpec v1 is one atomic single-file task.
- Multi-file work uses a bounded ordered workflow of distinct TaskSpecs.
- Current workflow limit remains 1–3 ordered steps.
- Workbench validates identity, scope, budgets and policy before mutation.
- Acceptance criteria and deterministic evidence establish completion.
- Proof PASS derives from verifier results, never persuasive narrative.
- Retry is classified, evidence-driven and explicitly bounded.
- The current agent retry limit is one controlled correction, never a loop.
- Runtime task execution does not automatically commit or push.
- Provider-specific logic must not bypass the canonical Workbench executor.
- Add no second executor, agent swarm or framework without Product Owner approval.

## Safety boundaries

Never use or recommend as a shortcut:

- `sudo` or privilege escalation;
- `git reset --hard`;
- force push or history rewriting;
- automatic stash, rollback or destructive cleanup;
- access to credentials, private keys or secrets;
- hidden shell execution;
- unbounded retry or autonomous background mutation.

Stop and inspect unexpected user changes. Do not overwrite, discard, hide or
silently include them.

Commit or push only when explicitly authorized, after scope, required checks and intended remote/branch are verified.

## Development loop

For each material implementation block:

1. Verify repository root, branch, HEAD, origin and worktree.
2. Read only files relevant to the current `STATE.md` action.
3. Define exact allowed files, budgets, acceptance and STOP conditions.
4. Make one coherent capability change.
5. Run focused tests first.
6. Run only regressions justified by shared contracts or risk.
7. Inspect stdout, stderr, exit codes, Git status and exact diff.
8. Commit and push only on full PASS.
9. Update project memory only when the factual state changed.

Prefer deterministic Python edits, exact patches and safe shell blocks.
Do not require `nano`.

## Product-first expansion

- Workbench development is real-project-first: use the completed kernel to create
  real independent projects rather than extending infrastructure for its own sake.
- Prefer visible end-to-end user capability over architectural polish.
- Every major milestone must either create a visible user capability or directly
  reduce time, cost or risk when delivering a real project.
- Implement large coherent capability blocks when their boundaries are factual.
- Reuse canonical context, provider, workflow, execution, acceptance and proof components.
- Verify proportionally: focused tests, affected regressions and one final gate.
- Do not build generic frameworks before a real project needs them.
- Do not add speculative safety architecture without a demonstrated user need.
- Every active milestone must enable a practical new user action.
- Every new project begins with a separate GitHub repository, repo-native Memory,
  an explicit source-of-truth hierarchy, and an MVP objective with acceptance.
- API providers are supporting components, not the product objective.
- Measure progress by completed accepted capabilities and real project outcomes,
  not by number of abstractions, agents, providers or tests.
- V4 is model-fusion-first: amplify external coding agents through grounded
  context, continuity, feedback, specialization and measured human attention.
- Extra models are justified only by expected outcome value over latency, usage,
  cost and coordination overhead; simple work uses one effective model.
- External CLI/API inference is sufficient; a local language model is optional.
- Preserve the pace rule: one substantial capability block → one proportional
  verification pass → commit → Memory → next milestone.

## Memory update policy

`STATE.md` changes after a material checkpoint, blocker or exact-next-action
change. Replace stale state; do not append session history.

`ROADMAP.md` changes only when a milestone starts, completes, blocks, reopens or
is reordered by the Product Owner.

`AGENTS.md` changes only when a durable product rule, safety boundary or
architectural invariant changes.

Do not maintain a parallel development log, repeated readiness vocabulary or
multiple checklists. Git history and evidence artifacts preserve history.

A model may propose a structured memory delta. The user or a deterministic
repository script applies it.

## Definition of Done

A milestone is complete only when its required evidence exists:

- implementation or other promised capability;
- focused tests;
- justified regressions;
- acceptance and dogfood when required;
- proof when required;
- exact changed scope;
- normal Git checkpoint and successful push;
- `STATE.md` and `ROADMAP.md` reconciled.

Planning detail, documentation volume, test count and commit count do not earn
progress by themselves.

## Working with the Product Owner

Match explanations to the current operator’s Linux and programming experience.

Use concise, ready-to-run commands. Explain what changes and why without
burying the next action in ceremony.

For substantive project work report:

- recommended model;
- verified baseline;
- action and factual outcome;
- exact changed scope;
- tests and exit codes;
- commit/push state;
- unresolved blocker;
- exact next action.

Avoid repetitive statements about unchanged architecture, product vision,
source hierarchy or documentation synchronization.

## Handoff essentials

- Product: terminal-first bounded AI execution; V4 plans model-fusion amplification.
- Owner: The repository operator; human remains final decision-maker.
- Method: TaskSpec → deterministic validation/execution → acceptance → evidence → proof.
- Memory: `AGENTS.md` + `ROADMAP.md` + `STATE.md` in Git.
- History: code, tests, commits and `.workbench` artifacts.
- Safety: no sudo, destructive Git, hidden execution or unbounded loops.
- Continuation: reconcile live Git with `STATE.md`, then follow one exact next action.
- Design: `docs/V4_MODEL_FUSION_AND_AMPLIFICATION.md`; planned is not implemented.
