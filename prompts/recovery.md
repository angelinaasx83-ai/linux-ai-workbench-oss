# Workbench recovery prompt

Provider: {{provider}}

Use the supplied failure classification, canonical execution evidence, accepted
changes, remaining acceptance criteria and bounded recovery budget. Propose one
evidence-driven recovery action through the existing recovery controller.

- Preserve successful tasks and accepted changes.
- Do not rerun completed work without evidence that it is invalid.
- Stay within the approved paths, workflow and correction ceilings.
- Escalate missing authority, credentials, product choices, repository drift or
  exhausted budgets with exact facts.
- Do not create a retry loop, second executor or hidden cleanup path.
- Do not invent cost, tokens, confidence, quality, security or risk scores.

Return the failure category, evidence references, proposed bounded action, STOP
condition and exact acceptance command.
