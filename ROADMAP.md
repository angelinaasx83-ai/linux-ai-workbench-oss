# Linux AI Workbench — Capability Roadmap

## Release history
Historical upstream capability roadmap. Private tags, commit history and evidence are not included in the public snapshot; this is not a new test report.

The canonical V1 base roadmap completed at 100% and remains frozen in Git.

- Release tag: `v0.1.0`.
- Completion commit: `[prior private checkpoint omitted]`.
- V1 phases P0–P6 and all weighted milestones are DONE.

V2 completed as a separate 100-point capability-expansion cycle.

- V2 completion dogfood commit:
  `[prior private checkpoint omitted]`.
- V2 Memory finalization checkpoint:
  `[prior private checkpoint omitted]`.
- V2 phases P7–P10 and all weighted milestones are DONE.
- V2 release tag target: `v0.2.0`.
- V1 and V2 weights are not counted again in V3 progress.

V4 — Model Fusion and Development Amplification — is complete at 100/100.

- Release checkpoint: annotated tag `v0.4.0` on the final P19.2 release commit.
- P18.1 implementation: `[prior private checkpoint omitted]`.
- P18.2 implementation: `[prior private checkpoint omitted]`.
- P19.1 implementation: `[prior private checkpoint omitted]`.
- P19.1 closure baseline: `[prior private checkpoint omitted]`.
- Bounded offline benchmark dogfood passed; no live provider amplification
  benchmark or invented score is claimed.

## V3 status and progress

- `DONE` receives its fixed V3 weight.
- `ACTIVE`, `PLANNED`, `BLOCKED` and `DEFERRED` receive zero.
- Progress measures accepted user capability and real project outcomes, not
  abstractions, agents, providers or test count.

```text
completed V3 weight / 100 × 100%
current verified V3 progress: 100 / 100 = 100%
```

## V3 phase summary

| Phase | Weight | Done | Status |
|---|---:|---:|---|
| P11 Product Factory and New-Project Bootstrap | 30 | 30 | DONE |
| P12 API-Native Intelligence and Automation | 25 | 25 | DONE |
| P13 Multi-Agent Delivery and Operations | 25 | 25 | DONE |
| P14 Real Product Launch and V3 Release | 20 | 20 | DONE |
| **V3 Total** | **100** | **100** | **100%** |

## Product architecture map

```text
Product Owner / natural-language goal
  → Product Factory and repo bootstrap
  → repository intelligence and Memory
  → planning, skills and sessions
  → coding-agent runtime and task-specific Context Compiler
  → approval-bound Fusion Session over the existing project session
  → provider proposals and canonical Workflow / TaskSpec validation
  → isolated agents/worktrees
  → bounded kernel and policy
  → acceptance, proof and canonical feedback / bounded continuation
  → GitHub PR/release
  → deployed real product and feedback
```

## P11 — Product Factory and New-Project Bootstrap

Purpose: turn a natural-language product idea into a separate, correctly
initialized, repo-native project ready for bounded implementation.

| ID | Capability | Weight | Status | New practical user action |
|---|---|---:|---|---|
| P11.1 | New-project bootstrap and Product Factory | 15 | DONE | From a bounded product brief, create a separate GitHub repository with repo-native Memory and MVP entrypoints after explicit confirmation. |
| P11.2 | MVP specification, architecture and vertical slice | 10 | DONE | Transform the product brief into a grounded MVP spec, architecture and first end-to-end implementation tasks. |
| P11.3 | Project portfolio and resume | 5 | DONE | List Workbench-managed projects and resume one using its own repo-native Memory. |

## P12 — API-Native Intelligence and Automation

Purpose: use programmatic AI and external APIs as bounded Workbench
providers/tools. API providers support delivery; they are not the product goal.

| ID | Capability | Weight | Status | New practical user action |
|---|---|---:|---|---|
| P12.1 | Minimal Gemini API provider with structured output | 15 | DONE | Call a secret-safe Gemini provider with timeouts, rate limits and usage/cost evidence. |
| P12.2 | Bounded tool calling and practical API bridges | 10 | DONE | Use function/tool calling only through bounded Workbench capabilities, adding Google Workspace or other bridges one practical use case at a time. |

## P13 — Multi-Agent Delivery and Operations

Purpose: coordinate architect, builder and reviewer roles without losing
deterministic control.

| ID | Capability | Weight | Status | New practical user action |
|---|---|---:|---|---|
| P13.1 | Role-based workflows and grounded handoffs | 15 | DONE | Run architect/builder/reviewer roles with grounded handoffs and acceptance/proof per task. |
| P13.2 | Isolated parallel work and bounded operations | 10 | DONE | Coordinate isolated parallel work, conflict readiness and scheduled work only under explicit budgets and human gates. |

## P14 — Real Product Launch and V3 Release

Purpose: prove Workbench by creating and launching one real useful product.

| ID | Capability | Weight | Status | New practical user action |
|---|---|---:|---|---|
| P14.1 | Real product MVP through P11–P13 | 15 | DONE | Select one real product and deliver an accepted MVP with measured time, usage, cost, failures and corrections. |
| P14.2 | Deployment, feedback, dogfood and V3 release | 5 | DONE | Ship a reviewable release or deployed MVP after deployment playbook, real-user feedback and full V3 dogfood. |

## Product ordering rationale

V3 stops extending Workbench infrastructure for its own sake. P11 first turns a
natural-language idea into a separate GitHub project with repo-native Memory.
P12 adds API-native intelligence only where it reduces delivery time or risk.
P13 coordinates multiple roles after single-project bootstrap is real. P14
proves the system by launching one real MVP. Generic plugin frameworks,
unlimited shell access, autonomous swarms and speculative scaling remain outside
the path until a real project forces them.

## Active milestone rule

During an active cycle, exactly one product milestone must be `ACTIVE`. At 100%,
zero milestones are `ACTIVE` and all weighted milestones are `DONE`. The active
implementation contract and exact next action belong only in `STATE.md`.

## Post-V3 strategic direction

The Product Owner selected V4 model fusion and development amplification as the
next release. P15 and P16 are DONE at 25/25 each, P17 is DONE at 20/20, P18 is
DONE at 15/15, and P19 is DONE at 15/15:
P17.1 delivered the goal-to-milestone controller and automatic continuation;
P17.2 delivered blocker recovery, isolated candidates and result selection;
P18.1 delivered the integration doctor, guide, prompts and skills at canonical
implementation commit `[prior private checkpoint omitted]`; P18.2
delivered model self-discovery, onboarding and portable integration packs at
canonical implementation commit `[prior private checkpoint omitted]`; P19.1
delivered matched agent-alone versus Fusion benchmarks and bounded offline
dogfood at canonical implementation commit
`[prior private checkpoint omitted]`.
P19.2 completes documentation, V3 migration guidance, factual v0.4.0 release
notes and the annotated release checkpoint. Canonical V4 progress is 100/100;
all weighted V4 milestones are DONE. The separate 100-point plan, progress,
architecture, target hypotheses, acceptance and non-goals are canonical in
[`docs/V4_MODEL_FUSION_AND_AMPLIFICATION.md`](docs/V4_MODEL_FUSION_AND_AMPLIFICATION.md).
No live-provider amplification target is yet achieved.

The Product Owner completed V5 as a real-project-first daily-driver cycle at
100/100: P20.1 delivered one-command missions and the Universal Model Access
Kit; P20.2 delivered one live Codex mission dogfood and operator UX
hardening at canonical implementation commit
`[prior private checkpoint omitted]`. Full V5 detail remains canonical
in [`docs/V5_DAILY_DRIVER_AND_REAL_PROJECT_DELIVERY.md`](docs/V5_DAILY_DRIVER_AND_REAL_PROJECT_DELIVERY.md).

The Product Owner opened V6 — Provider Independence and Local Intelligence.
P21.1 proves Claude Code as a full Codex replacement for the mission
workflow; P21.2 delivers the native Grok bridge and live Grok mission. V6 is
complete at 100/100.
## V6 status and progress

<!-- ACTIVE_WEIGHTED_CYCLE: V6 -->

`DONE` receives fixed weight; `ACTIVE`, `PLANNED`, `BLOCKED` and `DEFERRED`
receive zero. V6 progress is accepted user capability, not test volume.

| ID | Capability | Weight | Status | New practical user action |
|---|---|---:|---|---|
| P21.1 | Claude Code as a full Codex replacement | 40 | DONE | Run one real Claude-only mission end to end with a native `provider-command` launch and factual model self-identification, with zero Codex invocation. |
| P21.2 | Native Grok bridge and live Grok mission | 60 | DONE | Add a native Grok `provider-command`/`invoke` launch and run one live Grok mission end to end. |

```text
current verified V6 progress: 100 / 100 = 100%
```

Two unweighted post-V6 slices are DONE: provider runtime configuration,
health and degraded routing at `[prior private checkpoint omitted]`;
and Universal Model Onboarding and Documentation Architecture at
`[prior private checkpoint omitted]`. V6 remains 100/100. Their canonical contracts are in
[`docs/V6_PROVIDER_INDEPENDENCE_AND_LOCAL_INTELLIGENCE.md`](docs/V6_PROVIDER_INDEPENDENCE_AND_LOCAL_INTELLIGENCE.md),
`AGENTS.md`, and `MODEL_ONBOARDING_AND_INTEGRATION.md`.
