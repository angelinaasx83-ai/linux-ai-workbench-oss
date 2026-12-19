# V6 — Provider Independence and Local Intelligence

> Historical upstream design/capability notes. Private Git history and retained evidence are excluded; results below are not fresh public-release measurements.

V6 begins from the completed V5 checkpoint at commit
`[prior private checkpoint omitted]`. It proves that the mission
workflow is not Codex-dependent by running Claude Code as a full live
provider, then extends native provider-launch parity to further providers.

## Weighted plan

| Milestone | Weight | Status |
|---|---:|---|
| P21.1 Claude Code as a full Codex replacement | 40 | DONE |
| P21.2 Native Grok bridge and live Grok mission | 60 | DONE |
| **V6** | **100** | **100/100** |

## P21.1 capability

`./ai mission provider-command` previously granted a native, copy/paste-ready
launch command only to Codex; a ready Claude Code runtime always fell back to
manual prompt/file mode even though `scripts/ai_provider_claude.py` already
implements a full native adapter. P21.1 extends `NATIVE_PROVIDERS` in
`scripts/ai_mission.py` to include `claude`, so `mission provider-command`
and `mission next` grant Claude the same native treatment as Codex.

Two factual constraints, discovered only through live invocation, shaped the
native Claude command:

1. Claude Code's native tool restriction (`Read,Glob,Grep`, no Bash) cannot
   execute code, so it cannot compute the response's SHA-256 `result_digest`
   itself. The native command now pipes Claude's JSON output through a short
   deterministic Python transport step (`CLAUDE_DIGEST_PATCH_SCRIPT`) that
   recomputes and overwrites `result_digest` using the exact same
   canonicalization as `ai_mission._digest()`. Ingest validation is
   unchanged and unweakened; the model may write any 64-hex placeholder.
2. `--permission-mode plan` makes Claude Code apply its interactive Plan
   Mode system prompt even under `--print`, so it sometimes refuses to emit
   raw JSON and asks to call `ExitPlanMode` instead of following the pack's
   instructions. The native command uses `--permission-mode bypassPermissions`
   instead; the declared `--tools Read,Glob,Grep` allowlist (no Bash, Edit or
   Write) is the actual safety boundary and is unaffected by permission mode.

A third, independent defect was fixed in the same pass: `validate_model_response`
required `response.model_id` to equal `pack.model_id` exactly, including when
the pack's `model_id` was `None` because the human left `--model` unset. This
rejected a native provider's honest self-identification. The check now accepts
any bounded non-empty string (or `null`) when the pack's `model_id` is `None`,
and `ingest_response` persists that factual identity onto
`mission.selected_model`. Pinning `--model` at mission start still rejects any
silent model switch.

## Model Access Kit Memory Map addition

- native provider set: `NATIVE_PROVIDERS` in `scripts/ai_mission.py`;
- Claude digest transport: `CLAUDE_DIGEST_PATCH_SCRIPT` in `scripts/ai_mission.py`;
- Claude provider overlay: `_provider_overlay("claude", ...)` in `scripts/ai_mission.py`;
- factual model self-identification: `ingest_response` in `scripts/ai_mission.py`;
- existing native adapter (unchanged, separate code path): `scripts/ai_provider_claude.py`;
- targeted harness: `scripts/test_ai_mission_ux.py`.

## Authority

Unchanged from V5: `mutation_authorized`, `execution_authorized`,
`commit_authorized`, `push_authorized` and `merge_authorized` all remain
`false`. Workbench alone validates and executes. No Codex invocation, no
silent fallback and no automatic commit/merge/push/cleanup occurred.

## P21.1 time capsule

Selected and completed by the Product Owner on 2026-07-21. Claude Code is the
only live coding provider; Codex was never invoked. The retained live
repository is `/tmp/linux-ai-workbench-p21.1-live.f7802e/repository` on
isolated branch `p21.1-live-dogfood`.

Two earlier missions on that branch reached `POLICY_STOP`
(`REPOSITORY_DRIFT_POLICY_STOP`) and were abandoned, each immediately after a
live Claude CLI response exposed one of the two factual constraints above and
a corresponding code correction was committed to the isolated branch
(commits `283afb4` model-identity fix, `3306a02` permission-mode fix); neither
correction touched canonical `main`. Across those two abandoned missions and
the accepted one, the real `claude` CLI was launched six times against a real
mission pack: one clean valid JSON proposal (orphaned by the first drift,
never ingested), four explicit refusals (two from the Plan Mode ceremony, two
from Claude declining to fabricate a SHA-256 digest without a Bash tool), and
the one accepted invocation below. Two additional non-mission diagnostic
invocations were run first to characterize raw CLI flag behavior. Codex was
invoked zero times.

The accepted mission `mission-2bb2c7a52bf03b18` started at exact HEAD
`[prior private checkpoint omitted]` with explicit provider `claude`,
one allowed path (`docs/MODEL_ACCESS.md`) and one acceptance command
(`grep -qF "(P21.1)" docs/MODEL_ACCESS.md`). Claude Code identified itself
factually as CLI version `2.1.216 (Claude Code)` and self-reported model
`claude-sonnet-5` in its response; `mission.selected_model` was updated to
that value on ingest. Pack `pack-d11e7ef9908b9996` has digest
`64c243d197a5a801827c17da474c9aee9751e4c02c6da310e6758b02605d108e`; the
accepted response digest is
`f8c91ac54b978ac47786008eaed61cd32f89e3588cda6729917810f0f4f91dff`.

Workbench produced one acceptance result (`workflow_success: true`), one
factual feedback record, one evidence task capsule and proof `NOT_REQUESTED`
(the model's own proposal set `verify_proof: false` for this documentation
change). Terminal outcome is `DONE_SUCCESS`; the mission's persisted
`human_intervention_count` is 1 and `correction_counters.corrections` is 0.
Repository start/end HEAD in the isolated repository remained identical at
`[prior private checkpoint omitted]`; only the approved
`docs/MODEL_ACCESS.md` worktree file changed. There was no merge, commit,
push, cleanup or canonical-`main` mutation from mission execution itself.
Provider cost is `unavailable`; tokens and latency are `not_measured` in the
mission report.

Observed friction became product behavior exactly as in P20.2: the digest
self-computation expectation became an explicit transport step plus overlay
guidance; the Plan Mode refusal became a permission-mode change; the
model-identity mismatch became an accept-and-record rule. The implementation
checkpoint is the Git commit named `Add Claude-native mission delivery`; Git
history is authoritative for its SHA.

## Known limitations (P21.1)

- `build_report`'s `provider_model_history` still reflects each pack's
  requested `model_id` (which is `null` when the human left `--model`
  unset), not the response's factually self-reported model; the factual
  value lives on `mission.selected_model` and in the response artifact, not
  in that one report field.
- `build_discovery_report`'s `runtime_identity.runtime_version` is hardcoded
  to `None` for every provider, including Claude, even though `probe()`
  captures the real version string; this predates P21.1 and affects Codex
  identically, so it is left unchanged here.
- The native Claude launch command remains a fixed, non-configurable flag
  set; it is not yet tunable per mission.

## P21.2 capability

`./ai mission provider-command` and `./ai mission next` now grant a ready
Grok runtime native mode. The projected command is
`./ai mission invoke <mission-id>`. That command:

1. uses the exact selected provider `grok` only;
2. creates/reuses the Model Session Pack and a Grok-native prompt projection
   (full pack remains on disk; the projection inlines identity, digests,
   schemas, acceptance and allowed-file contents — live Grok Build cancelled
   and narrated when the full 100KB nested pack was inlined as one prompt);
3. launches Grok Build headless with `--prompt-file`, `--output-format json`,
   mutation tools disallowed, `--no-subagents`, `--no-plan`, `--max-turns 2`,
   and `--no-auto-update`;
4. parses outer Grok JSON, requires a string `text` field, rejects prose and
   code fences;
5. recomputes `result_digest` deterministically (same transport rule as
   Claude);
6. validates the full response contract (schema, mission, provider, HEAD,
   digests, paths, authority);
7. ingests only after validation;
8. stores raw outer response, extracted inner response and invocation
   metrics without projecting `thought` into human reports.

Manual prompt/file mode remains explicit. No silent fallback, no automatic
commit/merge/push, no authority expansion.

## Model Access Kit Memory Map addition (P21.2)

- native provider set includes `grok`: `NATIVE_PROVIDERS` in `scripts/ai_mission.py`;
- Grok native argv and outer/inner parsers: `scripts/ai_provider_grok.py`;
- managed invoke: `invoke_native_provider` / `./ai mission invoke`;
- Grok-native prompt projection: `render_grok_native_prompt`;
- metrics projection excludes `thought`: `extract_grok_metrics` /
  `human_report_metrics` / `build_report`;
- targeted harness: `scripts/test_ai_mission_grok.py` and
  `scripts/test_ai_mission_ux.py`.

## P21.2 time capsule

Selected and completed by the Product Owner on 2026-07-21. Grok Build is the
only live coding provider for this mission; Codex and Claude were not
invoked for the accepted dogfood path. The retained live repository is
`/tmp/linux-ai-workbench-p21.2-live.39180/repository` on isolated branch
`p21.2-live-dogfood`.

Earlier attempts on that branch timed out or returned prose when the full
nested Model Session Pack was inlined, when `--max-turns 1` cancelled mid
narration, and when empty `--tools ''` hit the shared non-empty argv guard.
Each defect produced an explicit failure (`PROVIDER_FAILED` /
`RESPONSE_REJECTED`) and a code correction on the isolated branch before the
accepted mission; none of those corrections mutated canonical `main`.

The accepted mission `mission-5b42c63dafd6b951` started at exact HEAD
`[prior private checkpoint omitted]` (live branch tip after the
pre-mission fixes) with explicit provider `grok`, one allowed path
(`docs/MODEL_ACCESS.md`) and one acceptance command
(`grep -qF (P21.2) docs/MODEL_ACCESS.md`). Pack `pack-2adc06e750a30073` has
digest
`0b7cf023d0cdf8715d0a1e8593e5b2be3af45ee311b84d67450c9173d20969e3`; the
accepted response digest is
`b834940787cadd3b4ea5557b66f6c2a91d96c765e2373be8affe788c562a9594`.

Observed runtime: Grok Build `0.2.106 (bde89716f6) [alpha]`. Outer envelope
model ID: `grok-4.5-build`. Factual metrics from the accepted invocation:
input tokens 12294, cache-read input tokens 640, output tokens 2447,
reasoning tokens 1800, total tokens 15381, model calls 1, turns 1, total
cost USD `0.039462`, provider invocation count 1. Session and request IDs
are retained in the local invocation artifact. `thought` was present in the
raw outer envelope and excluded from the human report.

Workbench produced one acceptance result (`workflow_success: true`), one
factual feedback record, one evidence task capsule and proof
`NOT_REQUESTED` (the model's proposal set `verify_proof: false`). Terminal
outcome is `DONE_SUCCESS`; `human_intervention_count` is 1 and
`correction_counters.corrections` is 0. Repository start/end HEAD in the
isolated repository remained identical; only the approved
`docs/MODEL_ACCESS.md` worktree file changed. There was no merge, commit,
push, cleanup or canonical-`main` mutation from mission execution itself.

The implementation checkpoint is the Git commit named
`Add native Grok mission delivery`; Git history is authoritative for its
SHA.

## Known limitations (P21.2)

- Full nested Model Session Packs are too large for reliable Grok Build
  headless JSON emission when inlined wholesale; the native path uses a
  digest-preserving projection and keeps the full pack on disk.
- Empty `--tools ''` is valid for Grok CLI but rejected by the shared
  non-empty argv process guard; native invoke uses an explicit
  `--disallowed-tools` list instead.
- When the model returns `model_id: null`, `mission.selected_model` stays
  unset even though outer `modelUsage` names `grok-4.5-build`; the factual
  model ID is retained in invocation metrics and the outer artifact.
- Gemini now has a Workbench-managed native invoke path; its long native
  invocation remains a separate `DEGRADED` provider issue documented below.

## Completed provider runtime-health follow-up slice

Status: DONE. This is an unweighted post-V6 vertical slice; it does not reopen
or reweight the completed 100/100 V6 plan. The canonical implementation commit
is `[prior private checkpoint omitted]` (`Add provider runtime health and
degraded routing`).

The slice centralizes provider-neutral runtime configuration for Codex, Claude,
Gemini and Grok. Repository-local configuration is optional, secret-free and
bounded in `.workbench/provider-runtime-v1.json`. Provider health persists in
the generated `.workbench/provider-health-v1.json` artifact as `READY`,
`DEGRADED` or `NOT_READY`.

A readiness or invocation timeout records `DEGRADED`; a later successful
readiness probe or invocation restores `READY`. `NOT_READY` providers are not
routing-eligible. Equivalent `READY` providers rank before `DEGRADED` ones,
while benchmark evidence ranks candidates within the same health tier. This
changes neither provider authority nor fallback behavior: provider output
remains proposal data and no automatic provider fallback is introduced.

`./ai provider health [provider] [--refresh]` reports the bounded health state
for one provider or the provider-neutral set. Refresh is explicit; ordinary
health reads reuse persisted facts when available.

## Model Access Kit Memory Map addition (provider runtime health)

- runtime configuration resolution and bounded health persistence:
  `scripts/ai_provider_runtime.py`;
- readiness/invocation observations and health recovery:
  `ProviderGateway` in `scripts/ai_provider_gateway.py`;
- managed native mission timeout/success observations: `invoke_native_provider`
  in `scripts/ai_mission.py`;
- health-tier eligibility and ranking: `scripts/ai_provider_routing.py`;
- provider runtime adapters: `scripts/ai_provider_codex.py`,
  `scripts/ai_provider_claude.py`, `scripts/ai_provider_gemini_cli.py` and
  `scripts/ai_provider_grok.py`;
- operator entrypoint: `./ai provider health [provider] [--refresh]`;
- focused offline harness: `scripts/test_ai_provider_runtime_health.py`.

## Provider runtime-health time capsule

Completed and pushed by the Product Owner on 2026-07-22. The Memory
reconciliation started from branch `main` with
`HEAD == origin/main == [prior private checkpoint omitted]` and a
clean worktree. Verification passed 158/158 relevant targeted tests and
`git diff --check`. No live provider was invoked during validation.

Gemini authentication, readiness and Workbench launch work. Its previous long
native invocation timeout is retained as a separate `DEGRADED` provider issue;
the timeout is not claimed fixed and is not classified as an authentication
failure. The unrelated pre-existing skill-schema inconsistency remains outside
this slice.

## Next milestone

V6 and the unweighted provider runtime-health follow-up slice are complete.
Product Owner chooses the next product cycle.
