# V5 — Daily Driver and Real-Project Delivery

> Historical upstream design/capability notes. Private Git history and retained evidence are excluded; results below are not fresh public-release measurements.

V5 begins from the immutable V4 release checkpoint: annotated tag `v0.4.0`
targets `[prior private checkpoint omitted]`. It turns the completed model
fusion kernel into a daily operator workflow and measures progress by accepted
real-project delivery.

## Weighted plan

| Milestone | Weight | Status |
|---|---:|---|
| P20.1 One-command missions and Universal Model Access Kit | 40 | DONE |
| P20.2 Live multi-provider mission dogfood and operator UX hardening | 60 | DONE |
| **V5** | **100** | **100/100** |

## P20.1 capability and architecture

`./ai mission start "<goal>"` creates a digest-bound persisted mission from
ordinary text. Human scope and acceptance are either supplied at start or with
explicit `mission approve`. Context is compiled through the existing task-
specific Context Compiler. A deterministic Model Session Pack projects that
grounded state for builder, reviewer, recovery or handoff roles.

Any model returns one `workbench_model_response` v1 object through file or
stdin. Ingest checks schema, identity, mission, provider/model/role, exact HEAD,
context/handoff digests, authority flags, allowed paths, acceptance mapping,
evidence references and result digest. It canonicalizes and preflights the
existing provider proposal schema but performs no mutation. `mission resume`
delegates only the validated Workflow to the canonical TaskSpec executor,
acceptance and proof verifier.

The mission layer is a projection over existing context, integration,
provider, handoff, Workflow, TaskSpec, evidence and proof contracts. It adds no
executor, provider abstraction, orchestration framework, service or daemon.

## Model Access Kit Memory Map

- operator lifecycle: `scripts/ai_mission.py` and `./ai mission`;
- context/proposal/execution: existing `ai_context_compiler.py`,
  `ai_agent_runner.py`, `ai_workflow_runner.py` and `ai_task_runner.py`;
- generic model instruction: `prompts/workbench-client.md`;
- response contract: `schemas/workbench-model-response-v1.json`;
- repository client skill: `.ai/skills/workbench-client/skill.json`;
- operator guide: `docs/MODEL_ACCESS.md`;
- discovery/onboarding projection: `scripts/ai_integration.py`;
- targeted harnesses: `scripts/test_ai_mission.py` and
  `scripts/test_ai_mission_ux.py`;
- runtime evidence: ignored `.workbench/missions/<mission-id>/` in the exact
  target repository.

## Authority and portability

Every provider authority flag is false for mutation, execution, commit, push
and merge. Provider overlays add factual invocation hints only. Portable
metadata excludes credentials, secret environment values, shell history and
irrelevant paths; the necessary exact machine repository root is isolated in
`machine_metadata`. `NOT_READY` is never a general blocker: explicit manual
prompt/file mode remains available without silent fallback.

## P20.1 time capsule

Selected by the Product Owner on 2026-07-21. The accepted capability requires
targeted mission/model-access tests, directly changed integration/skill/Memory
contracts, Python/shell syntax, Memory validation, diff validation and one
retained offline full-flow dogfood. No paid provider call is required or
claimed. Provider usage, cost and latency are `not_measured` or `unavailable`.

The full-flow dogfood must preserve its independent repository HEAD, create a
mission, pack, deterministic response, validated proposal, TaskSpec evidence,
proof, feedback and final report, and perform no canonical-main mutation,
commit, merge, push or cleanup. Live Git and the retained artifacts override
this capsule.

Accepted retained dogfood: `mission-d09f00d000000001` under
`/tmp/linux-ai-workbench-p20.1-dogfood.wnbs2o/repository`; PASS with one task
evidence capsule, one verified proof, unchanged isolated HEAD and no
commit/push/merge/canonical-main mutation. The final report remains at
`.workbench/missions/mission-d09f00d000000001/report.json` inside that retained
repository.

## P20.2 time capsule

Selected and completed by the Product Owner on 2026-07-21. The retained live
repository is `/tmp/linux-ai-workbench-p20.2-live.uCkMjA/repository` on isolated
branch `p20.2-live-dogfood`. Mission `mission-7d1c4b7762d1cf4b` started at exact
HEAD `[prior private checkpoint omitted]` with explicit provider `codex`,
one allowed path (`docs/MODEL_ACCESS.md`) and one acceptance command.

Codex CLI identified itself factually as `OpenAI Codex v0.144.6` using model
`gpt-5.6-sol`. Pack `pack-6cf52f8195d96d4a` has digest
`de2e3deb777831a20639067361ac246eb4f17b79e7f806d41388e7ac3ab494a3`;
the accepted response digest is
`8da85a1b3778e77a0f1944d70735c7dc8074cff03e2ae1d2c90fe04e0072f22e`.
The accepted mission used two explicit Codex inference calls: one proposal and
one factual correction attempt; the correction artifact had an invalid digest
and was rejected, while the original digest-valid proposal was safely
cross-walked from task ID to its exact approved path/command. One earlier
schema-rejected launch did not reach inference. Across the full operator
session there were four explicit Codex CLI launches: that pre-inference
rejection, one `needs_input` result for the abandoned over-broad mission, and
the two calls for the accepted mission. No other provider was invoked.

Workbench produced one acceptance result, one factual feedback record, one
evidence capsule and proof PASS. Final report digest is
`a607b72a2317eaa2d3e061ab1d7d847dee959ee4fce82725f51fd6572c0d1064`;
terminal outcome is `DONE_SUCCESS`; mission-record human interventions are 1
and correction/recovery counters are 0. Repository start/end HEAD remained
identical; only the approved document is modified in the retained worktree.
There was no merge, commit, push, cleanup or canonical-main mutation. Provider
cost is `unavailable`; tokens and latency are `not_measured` in the mission
report.

Observed friction became product behavior: explicit task targets keep context
budget priority; acceptance mapping accepts only exact path/task-ID crosswalks;
`mission next` resolves latest state; and `mission provider-command` emits
secret-safe pack/response paths, explicit Codex native launch or manual mode,
the following ingest command and immutable authority restrictions. The
implementation checkpoint is the Git commit named
`Harden live multi-provider missions`; Git history is authoritative for its SHA.

## Next milestone

V5 is complete at 100/100. No P21 milestone is invented here; the Product Owner
selects the next real-project-first delivery target.
