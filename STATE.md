---
schema_version: 2
project: Linux AI Workbench
current_phase: PROJECT_COMPLETE
current_milestone: PROJECT_COMPLETE
milestone_status: COMPLETE
weighted_progress: 100
last_verified_product_checkpoint: initial_bootstrap
current_work_item: PROJECT_COMPLETE
work_item_status: COMPLETE
updated_at: 2026-12-20
---

# Linux AI Workbench — Current State

## Product position

Historical upstream scope: V1–V6 were reported complete. V4 is released as annotated tag `v0.4.0`; V5 and V6
remain complete at 100/100. The unweighted post-V6 provider runtime-health slice
and Universal Model Onboarding and Documentation Architecture slice are DONE.

## Verified product state

Initial public snapshot; historical upstream results below are not new execution evidence. See public release verification separately.

- Universal Model Onboarding and Documentation Architecture is implemented at
  `[prior private checkpoint omitted]`.
- `MODEL_ONBOARDING_AND_INTEGRATION.md` is the permanent portable Master Prompt;
  `AGENTS.md` is the canonical repo-local contract after connection.
- The takeover chain is: Master Prompt → local runtime or grounded handoff →
  repository root → newest `00_PROJECT_SNAPSHOT.md` when present → `AGENTS.md`
  → `STATE.md` and active `ROADMAP.md` section → live Git and `./ai` state →
  Memory Map and relevant task/mission capsules → evidence/proof → handoff →
  `TAKEOVER PASS` or `TAKEOVER FAIL: <exact reason>`.
- Normal takeover does not probe providers, invoke a model or select a fallback.
- Final validation passed: 13/13 project Memory tests, 7/7 integration tests,
  Memory contract PASS and `git diff --check` PASS.
- Exact implementation scope: `AGENTS.md` and
  `MODEL_ONBOARDING_AND_INTEGRATION.md`.
- No live provider was invoked during validation. Blocker: none.

Live Git, tests and retained `.workbench` evidence override this state document.

## Current work item

No active implementation milestone.

## Active product milestone contract

None. V6 remains 100/100; completed post-V6 slices are unweighted.

## Stop conditions

Stop on repository or HEAD drift, corrupt artifacts, scope or acceptance
expansion, provider authority requests, credentials, silent fallback,
canonical executor duplication or unexpected user changes.

## Exact next action

Product Owner selects the next practical post-V6 vertical slice.
