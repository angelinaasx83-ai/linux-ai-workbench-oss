# Linux AI Workbench V4 — Model Fusion and Development Amplification

> Historical upstream design/capability notes. Private Git history and retained evidence are excluded; results below are not fresh public-release measurements.

Status: active V4 architecture. P15 and P16 are implemented, accepted and
complete at 25/25 each; P17 is implemented, accepted and complete at 20/20;
P18 is implemented, accepted and complete at 15/15; P19.1 is implemented,
accepted and complete at 10/10; P19.2 and P19 are complete at 5/5 and 15/15.
V4 is DONE at 100/100 with the `v0.4.0` release checkpoint. No later
capability is implemented merely because it is specified here.

## 1. Product mission

V4 combines Workbench continuity, grounded repository context, bounded
execution, factual evidence and accumulated project experience with strong
external coding models. The result must complete materially more accepted
development work than either Workbench or a coding agent used separately.

```text
practical result =
    model capability
    × grounded context quality
    × continuity
    × feedback quality
    × model specialization
    × accumulated project experience
    ÷ human operational friction
```

External CLI and API models perform expensive inference. The user's Linux
machine remains the coordination, repository and execution environment. A local
language model is optional, never a V4 prerequisite.

## 2. Practical amplification problem

A capable model still loses time when a user must repeatedly restate goals,
transport repository facts, translate test failures into new prompts, recover a
lost chat or decide manually which model should act next. P17.1 closes the
goal-to-accepted-milestone continuation gap within bounded controller authority;
P17.2 closes bounded blocker recovery, isolated candidate and result-selection
gaps. Later milestones still address integration and measured amplification.

V4 optimizes for fewer prompts, context transfers, repeated investigations,
terminal operations, interruptions and repeated failed approaches; faster
recovery; better specialization; longer completed cycles; and factual time,
usage, cost and quality measurement.

## 3. V1–V3 capabilities reused

V4 composes these live capabilities rather than redesigning them:

- repository intelligence, relevant-context packaging and repo-native Memory;
- persistent repository sessions, skills and playbooks;
- provider gateway, probes, Codex and Claude CLI adapters, Gemini API adapter,
  Ollama adapter, checked-in benchmarks and evidence-driven routing;
- bounded TaskSpec and 1–3 step workflow execution;
- one evidence-driven correction and repair attempt;
- architect, builder and reviewer workflows with grounded digest-linked handoffs;
- isolated branches/worktrees, parallel tasks and bounded operations;
- proposal preview, digest-bound approval, acceptance, proof and evidence;
- Product Factory project bootstrap/specification/portfolio resume;
- bounded GitHub and tool bridges.

These implementations remain canonical. V4 adds no second executor, workflow
engine, router, worktree manager, proof system or agent framework.

## 4. Exact capability gaps

V4 must close these factual gaps:

1. **P15.1 closed:** a provider-neutral proposal-only coding-agent runtime
   contract and Codex adapter now report factual capabilities, readiness,
   structured results, authority, digests, timing and unavailable data;
2. **P15.2 closed:** an approval-bound Codex-first Fusion Session now joins
   goal, progress, canonical execution feedback and one bounded continuation;
3. **P15.2 closed:** a task-specific Context Compiler now produces canonical
   and provider-projection digests through deterministic full rehydrate;
4. **P15.2 closed:** canonical execution evidence now compiles the next factual
   provider feedback packet after successful or failed work;
5. **P16.1 closed:** Claude, Gemini and Grok now reuse the proposal-only
   coding-agent runtime contract with exact provider dispatch and factual
   readiness;
6. **P16.2 closed:** checked-in capability benchmarks now support deterministic
   capability routing;
7. **P16.2 closed:** grounded cross-model handoff packets are implemented;
8. **P17.1 closed:** the goal-to-milestone controller and automatic continuation
   are implemented;
9. **P17.2 closed:** bounded blocker recovery, isolated candidates and factual
   result selection are implemented;
10. no accepted-run experience extraction feeding later sessions and skills;
11. no universal integration doctor, guide, prompt or skill installation UX;
12. no amplification benchmark comparing an agent alone with that same agent
    through Fusion;
13. **P15.2 partially closed:** `./ai develop` now exposes JSON/stdin `goal`,
    approval-digest-bound `start`, `continue` and `status`; natural-language goal
    input and a distinct `explain` surface remain deferred.

## 5. Architecture map

```text
Product Owner goal + Acceptance Contract
  → ./ai develop goal / start
  → Fusion Session projection over the existing project session
  → task-specific Context Compiler (full rehydrate)
  → P15.1 coding-agent runtime (proposal-only)
  → approval envelope + aggregate counters
  → existing Workflow / TaskSpec / effective-budget validation
  → existing execution + acceptance + proof/evidence
  → canonical feedback packet
  → one bounded continuation/correction or terminal result
  → ACCEPTED / BLOCKED / CANCELLED

P16.1 extends this foundation with multi-model adapters. P16.2 adds checked-in
capability benchmarks, deterministic routing and grounded cross-model handoffs.
P17.1 adds long-horizon goal-to-milestone control and automatic continuation.
P17.2 adds blocker recovery, isolated candidates and result selection. P18+
remains planned for universal integration and amplification metrics.
```

The Fusion controller owns coordination state only. Mutation remains in the
existing bounded executors and isolated-worktree paths.

## 6. Primary user experience

The implemented P15.2 surface is:

```text
./ai develop goal <contract.json|->
./ai develop start <contract.json|-> <approval-digest>
./ai develop continue <session-id>
./ai develop status <session-id> [--json]
```

`goal` validates the Acceptance Contract and creates the digest-bound approval
preview. `start` creates and executes the Fusion projection only after the exact
approval digest matches. `continue` resumes from persisted canonical state and
evidence. `status` reproduces stored canonical facts as a compact 13-line digest
or JSON. Direct natural-language goal input and `explain` remain deferred.

Human approval boundaries remain authoritative. The controller may continue
inside an already approved bounded milestone contract; new scope, risk or
authority returns to the human.

## 7. Canonical Fusion Session lifecycle

The exact implemented P15.2 state set is:

```text
CREATED → GROUNDED → MODEL_ACTIVE → PREVIEW_READY → APPROVED
→ EXECUTING → FEEDBACK_READY → CONTINUING
→ ACCEPTED | BLOCKED | CANCELLED
```

Every transition is append-only evidence. Invalid artifacts, baseline drift,
scope expansion or exhausted correction budgets stop safely.

Implemented ignored evidence shape, adapted to existing `.workbench`
conventions:

```text
.workbench/fusion/<session_id>/
  goal.json
  baseline.json
  context/
  events.jsonl
  progress.json
  results/
  digest.md
```

The Acceptance Contract is a sibling Fusion record rather than a Workflow or
TaskSpec field. The Fusion Session is a thin execution-bearing projection keyed
by the existing repository-session identity, not a second session system.
Artifacts are digest-linked, bounded, secret-safe and recoverable after
interruption. `ROUTED` and handoffs were added in P16.2, candidates in P17.2,
and `metrics.json` belongs to a later milestone.

## 8. Project Intelligence / Context Compiler

The compiler extends repository maps, Memory, relevant-context packages,
sessions and prior evidence. It creates one canonical task context digest, then
projects only what each provider/runtime needs. P15.2 deliberately recompiles
the complete bounded four-layer package on every contribution; differential
context remains deferred.

The canonical package selects:

- product purpose and current Memory position;
- live repository identity, branch, HEAD and worktree state;
- active goal, milestone and acceptance contract;
- accepted architecture decisions and existing capabilities;
- relevant files, symbols and tests;
- previous factual failures and rejected approaches;
- completed blocks, unresolved questions and exact next step.

Selection is deterministic where possible and records the baseline, included,
excluded and truncated sources, source digests, canonical digest, projection
digest and parent relation. Secret-like and denied paths remain excluded. The
digest identifies canonical meaning; a projection digest identifies provider
formatting.

## 9. Model-specific prompt and context compilation

Each projection preserves the same goal, baseline, decisions, acceptance and
failure facts while adapting schema, tool instructions, context size and prompt
shape to the runtime. Provider output never changes canonical facts.

Compilation records provider/model identity, runtime version, capability,
canonical context digest, projection digest, included facts, omissions,
budgets, expected response contract and authority boundary. Unsupported schema
features use a simpler provider-facing form followed by strict local validation.

## 10. Coding-agent runtime adapter contract

The V4 logical contract extends the existing provider gateway without bypassing
it. A runtime adapter must provide:

```text
capability_profile()  factual declared/probed capability data
probe()               executable/API/authentication/readiness facts
start()               begin one grounded bounded contribution
continue_contribution() resume only when factually supported
collect()             return structured output, usage and artifacts
```

Owned-process timeout and termination remain in the existing provider adapter;
the synchronous P15.1 runtime does not invent a separate interrupt handle.

Inputs include repository identity/baseline, role/task class, canonical and
projection digests, prompt, output contract, allowed scope, budgets and runtime
policy. Outputs include provider/model/runtime facts, result status, proposed
changes or plan/review, provider session reference when available, elapsed time,
usage/cost availability, tool facts, bounded diagnostics and artifact digests.

Profiles report only probed or benchmarked facts for planning, repository
editing, structured output, continuation, tool/MCP support, review,
large-context analysis, UI/browser work, latency and usage/cost availability.
Marketing claims are not capability truth.

## 11. Codex-first fusion path

P15.1 establishes the contract against Codex CLI by composing the live Codex
adapter and provider gateway. The implemented vertical slice is:

```text
grounded prompt + context/input digests + proposal-only authority
→ existing provider gateway and read-only ephemeral Codex adapter
→ locally validated structured result + output artifact digest
→ evidence suitable for later Fusion feedback
```

The CLI exposes runtime profile, probe and run. Provider session identity,
continuation, usage and cost remain explicitly unavailable. Tests and dogfood
use a deterministic fake Codex executable, so they make no provider network
call. The slice does not grant Codex mutation or execution authority.

P15.2 composes that proposal-only runtime with a Fusion Session, task-specific
Context Compiler and the existing canonical executor:

```text
Acceptance Contract + project-session identity + full-rehydrate context
→ proposal-only Codex contribution
→ digest-bound approval + five ordered validation gates
→ existing Workflow / TaskSpec execution + acceptance / proof
→ canonical evidence-only feedback
→ at most one automatic continuation or one correction
→ accepted block or factual blocker
```

The Fusion layer never branches on Codex-specific runtime kind and introduces no
second executor, workflow engine, worktree manager, session system, dynamic
router, Work Item abstraction or swarm framework.

## 12. Claude, Gemini and Grok path

P16.1 reuses the existing provider-neutral coding-agent runtime contract. Exact
runtime dispatch supports `codex`, `claude`, `gemini` and `grok`; no missing,
unknown or unready provider silently falls back to another provider. All remain
proposal-only with `mutation_authorized=false` and
`execution_authorized=false`.

- Claude uses a constrained Claude Code proposal runtime.
- Gemini uses headless structured output, an adapter-owned deny-all policy and
  factual authenticated-readiness probing. Installation is not confused with
  authenticated readiness, and the proposal-only boundary is hard and owned by
  the adapter.
- Grok uses an explicitly configured executable transport. The adapter does not
  invent a paid API integration.

Shared bounded provider-process execution prevents large stdin from bypassing
timeout and terminates and reaps complete owned process groups. Missing
executables or configuration produce structured not-ready results. Browser-only
models may consume/export grounded handoff packets but cannot claim terminal
execution. No provider is required for core Workbench installation.

## 13. Capability profiles and benchmark-derived routing

P16.2 implements the checked-in capability benchmark foundation and
deterministic capability routing.

The router chooses the narrowest effective path:

| Task class | Default path |
|---|---|
| Simple | one primary model |
| Medium implementation | builder or planner plus Workbench feedback |
| Difficult architecture | specialist architect then builder |
| Genuine blocker | independent alternative model |
| High-value ambiguous implementation | two isolated candidates and comparison |

Hard filters apply availability, policy, scope and required capabilities before
ranking. Ranking uses checked-in task-class benchmarks, recent factual session
results, latency, usage/cost availability and quality. Extra models run only
when expected acceptance or recovery value exceeds latency, usage, cost and
coordination overhead. The routing explanation is persisted.

## 14. Closed execution-feedback-continuation loop

```text
human goal
→ grounded context
→ model plan or implementation
→ existing Workbench preview/execution
→ factual diff/tests/acceptance/proof
→ structured feedback to the model
→ correction or next-step decision
→ continuation
→ accepted milestone or factual blocker
```

P15.2 implements this loop with feedback derived only from canonical
Workflow/Task results, acceptance evidence, bounded streams, SYSTEM-AC criteria,
verifier verdict and digests. Verifier PASS proves evidence integrity; it does
not imply functional acceptance PASS. Successful tasks are not rerun.

Authority is checked in this exact order: approval envelope, Fusion aggregate
counters, Workflow validation, TaskSpec validation and effective-budget clamp.
The approval envelope and aggregate limits can only narrow lower-level
authority. The provider remains proposal-only.

## 15. Cross-model grounded handoff packets

P16.2 implements the grounded cross-model handoff.

A portable packet contains goal, repository/baseline identity, current milestone,
accepted decisions, canonical context digest, relevant source references,
completed work and proof, failed/rejected approaches, blocker, remaining
acceptance, exact requested contribution and authority limits. It contains no
credentials and does not imply filesystem or tool access.

Packets are canonical JSON plus a bounded readable projection, digest-linked to
source artifacts. The receiver reports its access mode and validates baseline
freshness before relying on the packet.

## 16. Candidate comparison using isolated worktrees

Candidate Lab reuses existing isolation and bounded operations:

```text
model A → isolated candidate A
model B → isolated candidate B
→ same deterministic tests and acceptance
→ changed scope + diff complexity + proof comparison
→ selected candidate or human decision
```

It creates no second worktree engine and performs no automatic merge or cleanup.
Comparison includes acceptance/proof, changed paths, added/deleted lines,
contract compliance, correction count, elapsed time and available usage/cost.
Quality that cannot be decided deterministically is presented to the human.

## 17. Shared project experience and skill extraction

After accepted runs, Experience Memory may extract explicit, reviewable facts:
successful patterns, file/test relationships, reliable prompt structures,
provider strengths by task class, failure modes, rejected approaches and useful
skills/playbooks. Provenance links every lesson to accepted evidence.

The default store is bounded JSON/JSONL, repo-native Memory where durable product
state belongs, and existing checked-in skills. No embeddings or vector database
are introduced by default. Stale or contradicted experience is superseded, not
silently treated as truth.

## 18. Blocker recovery and escalation

Failures are classified as input, policy/scope, repository drift, provider
availability/authentication, provider output, execution/infrastructure,
acceptance, review or unresolved product decision. Recovery first uses existing
evidence and the same grounded context, not a fresh repository investigation.

The controller may use the existing bounded correction, choose a benchmarked
alternative provider, or open isolated candidates when the session contract
permits it. It escalates with exact facts when authority, product choice, new
scope, unavailable credentials or exhausted budgets require the human.

## 19. Human attention budget

Every session records a planned attention budget: expected approvals, decisions,
manual prompts, terminal operations and attention minutes. The router minimizes
interruptions and batches reviewable facts, but never hides a required decision.

An attention event records why the human was needed, alternatives, evidence and
time to resolution. Routine successful continuation inside approved bounds does
not ask the user to rewrite prompts.

## 20. Usage, latency, cost and quality measurement

`metrics.json` distinguishes observed facts from estimates and unavailable data.
It records wall-clock and provider latency, provider calls, context/output usage
when reported, monetary cost only when factually available, manual operations,
attention minutes, accepted scope, acceptance/proof results and corrections.
Missing usage or cost is `available: false`, never zero. Secrets, raw credentials
and unbounded provider output are never metrics.

## 21. Amplification benchmark methodology

Use matched tasks and the same external coding agent in two modes:

```text
control: agent alone
treatment: same agent through Workbench Fusion
```

Task definitions, repository baselines, acceptance, allowed scope and stop
conditions must match. Use multiple practical task classes and report failures,
not only successful runs. Compare medians and raw run evidence for:

- accepted work items per hour and logical blocks per session;
- manual prompts and terminal operations;
- context-restatement count and interruption resume time;
- first-pass acceptance, corrections and repeated failures;
- elapsed time, provider calls and factual token/usage/cost;
- human attention minutes and final accepted scope.

Initial target hypotheses are: at least 70% fewer manual operations, 90% less
repeated context explanation, 90% faster resume, 2× completed accepted blocks,
40% fewer repeated failed approaches, and no regression in factual
acceptance/proof quality. These are release targets, not achieved claims.

## 22. V4 phased roadmap — 100 points

`DONE` receives weight; `ACTIVE`, `PLANNED`, `BLOCKED` and `DEFERRED` receive
zero. V4 weighting remains here while root Memory preserves V3 terminal semantics.

| Phase | Weight | Milestone | Weight | Current status |
|---|---:|---|---:|---|
| P15 Codex Fusion Foundation | 25 | P15.1 Coding-agent runtime contract and Codex adapter | 12 | DONE |
|  |  | P15.2 Fusion Session, Context Compiler and closed feedback loop | 13 | DONE |
| P16 Multi-Model Capability Mesh | 25 | P16.1 Claude, Gemini and Grok runtime adapters | 12 | DONE |
|  |  | P16.2 Capability benchmarks, routing and grounded cross-model handoffs | 13 | DONE |
| P17 Long-Horizon Milestone Delivery | 20 | P17.1 Goal-to-milestone controller and automatic continuation | 10 | DONE |
|  |  | P17.2 Blocker recovery, isolated candidates and result selection | 10 | DONE |
| P18 Universal Integration and Self-Onboarding | 15 | P18.1 Integration doctor, guide, prompts and skills | 8 | DONE |
|  |  | P18.2 Model self-discovery, onboarding and portable integration packs | 7 | DONE |
| P19 Amplification Proof and V4 Release | 15 | P19.1 Agent-alone versus Fusion benchmarks and real-project dogfood | 10 | DONE |
|  |  | P19.2 Documentation, migration, release and v0.4.0 checkpoint | 5 | DONE |
| **V4 Total** | **100** |  | **100** | **100%** |

P15.1 acceptance is complete: the provider-neutral runtime contract, Codex
adapter composition, factual profile/probe, structured success/failure results,
10/10 focused tests and deterministic non-destructive CLI vertical slice pass.

### P15.2 accepted Fusion capsule

Status: `13/13 DONE`; P15 overall: `25/25 DONE`. The implementation checkpoint
is `[prior private checkpoint omitted]`.

Exact implementation scope:

- implementation: `scripts/ai_fusion_session.py`,
  `scripts/ai_context_compiler.py`, `scripts/ai_fusion_feedback.py`;
- tests: `scripts/test_ai_fusion_session.py`,
  `scripts/test_ai_context_compiler.py`, `scripts/test_ai_fusion_feedback.py`;
- integration: `ai`, `scripts/capabilities.sh`, `scripts/doctor.sh`.

The accepted contract composes existing project sessions, Workflows, TaskSpecs,
proof/evidence, worktrees and executors. Approval authority can only narrow
lower-level authority. Validation order is approval envelope, Fusion aggregate
counters, Workflow validation, TaskSpec validation and effective-budget clamp.
Provider output remains proposal-only. Context uses full rehydrate;
differential context remains deferred. Feedback uses canonical evidence only,
and verifier PASS remains distinct from acceptance PASS.

Effective Fusion ceilings are:

| Ceiling | Value |
|---|---:|
| `max_provider_calls_total` | 3 |
| `max_automatic_continuations` | 1 |
| `max_correction_attempts` | 1 |
| `max_taskspec_executions` | 6 |
| `max_workflow_steps_total` | 6 |
| `max_acceptance_commands` | 6 |

Observed final evidence:

- `python3 scripts/test_ai_fusion_session.py` — PASS, 13/13;
- `python3 scripts/test_ai_context_compiler.py` — PASS, 5/5;
- `python3 scripts/test_ai_fusion_feedback.py` — PASS, 6/6;
- non-vacuous `git diff --check` over `scripts/ai_fusion_session.py` and
  `scripts/test_ai_fusion_session.py` — PASS;
- repository mutation check around the independent review — PASS.

Claude Opus performed the focused read-only blocker-fix review and found no
implementation defect. It statically confirmed exit 2 without traceback for
corrupt/schema-invalid Fusion artifacts, exact persisted workflow `exit_code`
recovery from `FEEDBACK_READY`, no correction/provider budget spend on policy
stop, and mutation-free rejection of terminal-session continuation. Its initial
BLOCKED result was limited to denied test execution and a vacuous diff check for
untracked files; both evidence gaps were then closed directly. The final Claude
invocation reached the account session limit before another verdict, which was
an infrastructure/quota interruption rather than a product blocker.

### P16.1 accepted multi-model runtime capsule

Status: `12/12 DONE`. The implementation checkpoint is
`[prior private checkpoint omitted]`.

The existing provider-neutral coding-agent runtime contract is reused. Exact
dispatch supports `codex`, `claude`, `gemini` and `grok` without silent fallback,
and all provider output remains proposal-only with
`mutation_authorized=false` and `execution_authorized=false`. Shared bounded
provider-process execution covers timeout during large-stdin delivery and
termination/reaping of complete owned process groups. Claude uses a constrained
Claude Code proposal runtime. Gemini uses headless structured output, a hard
adapter-owned deny-all proposal boundary and a factual authenticated-readiness
probe. Grok uses explicitly configured executable transport and does not claim
a paid API integration. Missing executables or configuration return structured
not-ready results.

Accepted blocker fixes:

- large stdin cannot bypass timeout;
- complete owned process groups are terminated and reaped;
- Gemini has a hard adapter-owned proposal-only boundary;
- Gemini installation is not confused with authenticated readiness.

Accepted evidence:

- initial related suites — PASS, 112/112;
- initial P16.1 acceptance — PASS, 12/12;
- corrected P16.1 offline suite — PASS, 17/17;
- focused blocker regressions — PASS, 5/5;
- coding-agent runtime — PASS, 10/10;
- provider gateway — PASS, 10/10;
- Claude adapter — PASS, 9/9;
- compile, syntax and non-vacuous diff checks — PASS;
- Claude final focused blocker-fix review — PASS;
- unresolved blocker — none.

### P16.2 accepted capability mesh capsule

Status: `13/13 DONE`; P16 overall: `25/25 DONE`.

The accepted capability mesh closed in three implementation checkpoints:

- P16.2A capability benchmark foundation —
  `[prior private checkpoint omitted]`;
- P16.2B deterministic capability routing —
  `[prior private checkpoint omitted]`;
- P16.2C grounded cross-model handoff —
  `[prior private checkpoint omitted]`.

At closure, branch `main` had HEAD == `origin/main` ==
`[prior private checkpoint omitted]`; the worktree was clean before the
documentation update. P16.2 and P16 are DONE. Unresolved blocker: none.

### P17.1 accepted goal-to-milestone capsule

Status: `10/10 DONE`.

- canonical implementation commit:
  `[prior private checkpoint omitted]`;
- at closure, branch `main` had HEAD == `origin/main` at that commit and the
  worktree was clean before the documentation update;
- P17.1 targeted tests: 11/11 PASS;
- directly related regressions: 67/67 PASS;
- unresolved blocker: none.

### P17.2 accepted blocker-recovery and candidate-selection capsule

Status: `10/10 DONE`; P17 overall: `20/20 DONE`; canonical V4 progress:
`70/100`. P18.1 is NEXT and remains PLANNED.

- canonical implementation commit:
  `[prior private checkpoint omitted]`;
- at closure, branch `main` had HEAD == `origin/main` at that commit and the
  worktree was clean before the documentation update;
- P17.2 focused tests: 8/8 PASS;
- direct dependency tests: 77/77 PASS;
- doctor: 11 passed, 0 warnings, 0 failures;
- unresolved blocker: none.

### P18.1 accepted universal-integration capsule

Status: `8/8 DONE`; P18 overall: `8/15`; canonical V4 progress: `78/100`.
P18.2 is NEXT and remains PLANNED.

- canonical implementation commit:
  `[prior private checkpoint omitted]`;
- at closure, branch `main` had HEAD == `origin/main` at that commit and the
  worktree was clean before the documentation update;
- integration doctor and provider-specific guide surfaces reuse the existing
  CLI, provider runtime, routing facts and capability registry;
- builder, reviewer, handoff and recovery prompts plus strict repository-native
  skill manifests are checked in;
- focused deterministic offline coverage is in
  `scripts/test_ai_integration.py`; runtime tests were not rerun in this
  documentation-only closure;
- unresolved blocker: none.

### P18.2 accepted self-discovery and portable-pack capsule

Status: `7/7 DONE`; P18 overall: `15/15 DONE`; canonical V4 progress: `85/100`.
P19.1 is NEXT and remains PLANNED.

- canonical implementation commit:
  `[prior private checkpoint omitted]`;
- at closure, branch `main` had HEAD == `origin/main` at that commit and the
  worktree was clean before the documentation update;
- deterministic model integration discovery and factual onboarding reuse the
  canonical provider runtime, benchmark, routing and grounded handoff contracts;
- portable integration packs provide deterministic export, digest-linked
  validation and provider identity/runtime/authority compatibility checks;
- output remains secret-safe, with no silent fallback, proposal invocation or
  repository mutation;
- implementation tests were not rerun in this documentation-only closure;
- unresolved blocker: none.

### P19.1 accepted amplification-benchmark capsule

Status: `10/10 DONE`; P19 overall: `10/15`; canonical V4 progress: `95/100`.
P19.2 is NEXT and remains PLANNED.

- canonical implementation commit:
  `[prior private checkpoint omitted]`;
- at closure, branch `main` had HEAD == `origin/main` at that commit and the
  worktree was clean before the documentation update;
- matched `agent_alone` versus `fusion` scenarios preserve the same exact
  repository HEAD, task intent, acceptance contract and provider/model identity;
- retained isolated worktrees support factual machine-readable comparison,
  evidence, proof and changed-scope tracking plus interruption-safe resume;
- no invented scores, silent fallback or canonical branch mutation is allowed;
- bounded offline dogfood: PASS; live provider execution: not run;
- tokens and resume time: `not_measured`; provider cost: `unavailable`; no
  values were invented;
- implementation and dependency tests were not rerun in this
  documentation-only closure;
- unresolved blocker: none.

### P19.2 accepted v0.4.0 release capsule

Status: `5/5 DONE`; P19 overall: `15/15 DONE`; V4 overall: `100/100 DONE`.

- public README, command/capability references, integration guidance, benchmark
  evidence, V3 migration guidance and v0.4.0 release notes are synchronized;
- the release preserves the canonical P18.1 implementation
  `[prior private checkpoint omitted]`, P18.2 implementation
  `[prior private checkpoint omitted]`, P19.1 implementation
  `[prior private checkpoint omitted]`, and P19.1 closure baseline
  `[prior private checkpoint omitted]`;
- the existing repository release convention requires an annotated `v0.4.0`
  tag on the release commit containing this capsule;
- bounded offline benchmark dogfood is PASS; live provider amplification was
  not run; tokens and resume time remain `not_measured`; provider cost is
  `unavailable`; no score or missing value is invented;
- Codex and Claude can be ready, while Gemini may be absent and the Grok bridge
  may be unconfigured; `NOT_READY` does not block the Workbench core;
- no implementation, benchmark, runtime, adapter or execution behavior changed;
- the Product Owner accepted the release checkpoint with the live-provider
  amplification limitation recorded rather than converted into an achievement;
- P19.2 reran no implementation, provider, runtime, doctor, selftest, benchmark
  or broad regression suite;
- unresolved blocker: none.

## 23. Dogfood and release acceptance

V4 release required all weighted milestones DONE; focused and justified
regression tests; agent-alone versus Fusion benchmark evidence; at least one real
project milestone delivered through `./ai develop`; interruption/recovery and
blocker/candidate dogfood; exact usage/latency/cost availability reporting;
working onboarding/integration packs; no acceptance/proof regression; clean,
pushed Git checkpoints; reconciled Memory; and the normal `v0.4.0` release
checkpoint. P19.2 closes the documented release at 100/100 by Product Owner
decision with prior accepted evidence preserved. The live provider amplification
benchmark remains explicitly not run, so no target hypothesis is claimed as
achieved.

## 24. Explicit non-goals

- changing model weights, training a foundation model or requiring a local LLM;
- autonomous unbounded mutation, retry, shell, network, commit or push;
- replacing TaskSpec, workflows, provider gateway, router, isolation or proof;
- an agent swarm or generic orchestration framework;
- using multiple models for every task;
- hard-coded provider marketing rankings;
- embeddings or a vector database by default;
- hidden credentials, provider calls or cost estimates;
- automatic candidate merge, cleanup, rollback or destructive Git operations;
- weakening human objectives, approval boundaries or factual acceptance.

## 25. V4 Memory Map and migration from V3

V3 remains complete and immutable as a historical release state. The root
Memory validator continues to represent that terminal 100% state; V4 weighting
is tracked in this design. P15 through P19 are complete at 100/100. Existing
commands and artifacts remain valid; P15.2 adds versioned ignored Fusion
artifacts plus the JSON/stdin `develop` UX, P16.1 adds proposal-only
Codex/Claude/Gemini/Grok runtime dispatch, P16.2 adds capability benchmarks,
deterministic routing and grounded cross-model handoffs, and P17.1 adds the
goal-to-milestone controller and automatic continuation without rewriting prior
`.workbench` evidence. P17.2 adds blocker recovery, isolated candidates and
result selection. P18.1 adds the integration doctor, guide, prompts and skills;
P18.2 adds deterministic model integration discovery, factual onboarding and
portable integration pack export and validation. P19.1 adds exact-HEAD matched
agent-alone versus Fusion benchmark scenarios, retained isolation, factual
comparison evidence and interruption-safe resume. P19.2 synchronizes public
documentation, command references, migration and release notes and establishes
the `v0.4.0` checkpoint. The operational migration path is documented in
[`V4_MIGRATION.md`](V4_MIGRATION.md).

No P20 or V5 milestone is defined. The next strategic action is Product Owner
selection of a real-project-first milestone using the completed Workbench.

## 26. Time-capsule decision record

The Product Owner selected model fusion and measurable development amplification
as V4 direction on 2026-07-20. The durable decision record is
[`decisions/2026-07-20-v4-model-fusion.md`](decisions/2026-07-20-v4-model-fusion.md).
Live Git, tests and evidence always override that historical record.

The 2026-07-21 release time capsule closes V4 at 100/100. Its release commit is
the target of annotated tag `v0.4.0`; the accepted P18.1, P18.2, P19.1
implementation and P19.1 closure checkpoints are recorded in the P19.2 capsule
above. Live-provider amplification remains unmeasured rather than inferred.

## Universal Integration Pack

P18.1 exposes these commands:

```text
./ai integrate doctor [provider]
./ai integrate discover [provider] [--json]
./ai integrate onboard <provider-id> [--json]
./ai integrate pack export <provider>
./ai integrate pack validate <pack.json|->
./ai integrate guide [provider]
./ai integrate prompt <builder|reviewer|recovery|handoff> [provider]
./ai integrate skills
```

A new model must discover Workbench, report browser/CLI/API/skill/MCP/ACP or
other live access accurately, explain supported connection options and guide the
user without claiming access it lacks. Installation remains credential-safe and
core Workbench remains provider-independent.
