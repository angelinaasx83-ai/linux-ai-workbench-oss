# Matched Fusion benchmarks

The P19.1 benchmark compares one coding agent operating alone with the same
provider and model operating through the existing Fusion contracts. It records
factual evidence only. It does not calculate a quality score, apply hidden
weights, infer missing metrics, or treat provider narrative as proof.

## Workflow

List the checked-in scenarios:

```text
./ai benchmark fusion list
./ai benchmark fusion list --json
```

Prepare a matched run from a clean repository at its exact current `HEAD`:

```text
./ai benchmark fusion run <scenario-id-or-scenario.json>
```

The command creates two retained Git worktrees from the same baseline, one for
`agent_alone` and one for `fusion`. It writes the matched task contract,
interruption-safe placeholder results, comparison, human report, run manifest,
and evidence manifest under:

```text
.workbench/fusion-benchmarks/<run-id>/
```

An incomplete preparation returns exit code 1. This is an explicit outcome,
not a provider failure. The benchmark command never invokes a provider or a
Fusion session. The operator runs the two modes in their recorded worktrees
under the existing proposal, execution, acceptance, and proof contracts, then
imports both factual result artifacts together:

```text
./ai benchmark fusion run <scenario-id-or-scenario.json> \
  --agent-result <agent-alone-result.json> \
  --fusion-result <fusion-result.json>
```

Both inputs must match the prepared scenario, exact repository baseline,
provider/model identity, task contract, and isolated execution envelope. A
rerun without imported paths reuses valid retained artifacts, so interrupted
review can continue without creating duplicate worktrees.

Validate and compare two standalone result artifacts or render an existing
comparison:

```text
./ai benchmark fusion compare <agent-alone-result.json> <fusion-result.json>
./ai benchmark fusion report <comparison.json>
```

## Matched contract

Both modes receive the same goal, allowed changed-file scope, acceptance
criteria, shared context references, provider identity, model identity, and
repository `HEAD`. The agent-alone envelope explicitly excludes Workbench
context compilation, routing, grounded handoff, feedback, continuation,
correction, and recovery. The Fusion envelope declares only the corresponding
capabilities already implemented by the Workbench.

The benchmark does not authorize repository mutation or provider execution.
Those actions remain governed by their existing bounded contracts. It never
merges, cleans up, commits, or pushes benchmark worktrees, and it verifies that
the canonical checkout is unchanged while preparing or importing evidence.

## Results and measurements

Every scenario, mode result, comparison, run manifest, and evidence manifest is
deterministic JSON with a schema version, stable field ordering, and a canonical
SHA-256 digest. Results include acceptance, proof, changed-file scope, evidence
references, continuation/recovery outcomes, and metrics where the source
artifacts actually establish them.

Supported metrics include accepted work items, commands, provider invocations,
manual prompts, context restatements, human interventions, elapsed/resume time,
logical blocks, corrections, recovery attempts, terminal operations, tokens,
and cost. Each metric is one of `measured`, `not_measured`, or `unavailable`
with an explicit unit and reason. A delta is emitted only when both matched
values are measured. Missing usage, cost, attention, or timing facts are never
invented.

Validation fails closed for mismatched task or acceptance contracts, repository
heads, provider/model identities, authority expansion, malformed evidence,
unsupported schemas, invented score fields, unsafe changed-file scope, or any
attempted silent fallback.

## v0.4.0 evidence status

The release checkpoint includes bounded offline benchmark dogfood: PASS. A live
provider amplification benchmark was not run. Tokens and resume time remain
`not_measured`; provider cost is `unavailable`. No missing value, quality score,
or amplification result is inferred or invented.
