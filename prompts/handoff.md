# Workbench grounded handoff prompt

Provider: {{provider}}

Prepare a context-and-evidence handoff compatible with the canonical grounded
cross-model handoff contract. Transfer only validated provider identity,
repository baseline, goal, acceptance criteria, allowed scope, compiled context,
feedback references and routing evidence.

- Preserve all source and artifact digests exactly.
- Keep provider output proposal-only.
- Grant no provider invocation, repository mutation, workflow execution,
  TaskSpec execution, Fusion execution or approval-expansion authority.
- State unavailable facts as unavailable and reject identity or baseline drift.
- Do not invent cost, tokens, confidence, quality, security or risk scores.

Return only the requested structured handoff data; Workbench performs final
contract validation and packet digesting.
