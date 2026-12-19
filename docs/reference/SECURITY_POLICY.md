# Linux AI Workbench Security Policy

This document defines the current security boundaries and safety rules for Linux AI Workbench.

It describes both:

- security properties currently enforced by implementation contracts;
- repository and development policies that must be preserved by humans, AI models, and future local agents.

These are not always the same thing.

A rule documented here must not be described as technically enforced by code unless the live implementation actually enforces it.

For current factual system state, prefer:

    ./ai help
    ./ai doctor
    ./ai capabilities
    ./ai status

Also inspect:

    git status
    git diff
    git log

## Core security principle

The Workbench must preserve explicit separation between:

    observation
        ↓
    evidence
        ↓
    analysis
        ↓
    proposal
        ↓
    human review
        ↓
    possible approval
        ↓
    possible execution authorization
        ↓
    possible execution

These stages must not be silently collapsed.

The central boundaries are:

    proposal != approval
    approval != execution authorization
    suggested command != executable authorization

AI-generated text alone is not permission to execute commands.

A structurally valid proposal is not automatically approved.

An approved proposal is not automatically executable authorization.

## Current implementation boundary

The current repository contains:

- an explicit single-command execution recorder;
- a single-command execution-to-task-package pipeline;
- structured AI analysis-result validation;
- structured safe-proposal validation;
- source-linkage verification;
- read-only human proposal review projection.

The current repository does not yet implement:

- an autonomous coding-agent loop;
- automatic repository-wide file discovery for task execution;
- automatic source-file editing;
- automatic patch application;
- automatic retry-and-fix loops;
- automatic test selection;
- automatic commits;
- automatic pushes;
- sudo execution;
- direct API integration with GPT, Grok, Gemini, or another remote model.

Future plans must not be treated as present security properties or present capabilities.

## Explicit command execution boundary

The current command execution foundation can execute one explicitly supplied argv command.

Implemented by:

    scripts/ai_command_record.py

And used by:

    scripts/ai_execution_pipeline.py

The current runner intentionally:

- accepts explicit argv;
- uses `subprocess.run`;
- does not use `shell=True`;
- runs the target command once;
- captures stdout separately;
- captures stderr separately;
- records exit code;
- records timing;
- records Git state before and after when available.

It does not automatically:

- retry;
- patch;
- fix;
- commit;
- classify arbitrary commands into autonomous actions.

This capability must not be confused with AI-driven execution authorization.

An explicitly invoked command runner existing in the repository does not mean that an AI proposal is allowed to execute commands.

## Structured execution-record policy

The current execution-record implementation records policy flags including:

    auto_retry = False
    auto_patch = False
    auto_fix = False
    auto_commit = False

These flags describe the current structured execution policy.

They must not be silently changed or bypassed by future automation.

Any future change to these defaults requires explicit design review and appropriate tests.

## AI task-package boundary

The current task-package layer:

- reads an existing execution record;
- preserves observed evidence;
- validates the execution-record contract;
- creates a bounded AI-readable projection;
- can mark truncated stdout or stderr;
- does not execute commands;
- does not call an AI model;
- does not retry;
- does not patch;
- does not fix;
- does not commit.

A task package is evidence for analysis.

It is not execution authorization.

## AI analysis-result boundary

The current structured AI analysis-result contract preserves an analysis-only boundary.

Current policy includes:

    human_review_required = True
    command_execution_allowed = False
    file_edit_allowed = False
    auto_retry = False
    auto_patch = False
    auto_fix = False
    auto_commit = False

The analysis-result layer does not:

- call an AI model;
- execute commands;
- edit files;
- retry failed commands;
- apply patches;
- fix code;
- create commits.

An AI analysis result is analysis data.

It is not approval.

It is not authorization to execute commands.

It is not authorization to edit files.

## Safe-proposal boundary

The current safe-proposal contract requires:

    human_review_required = True
    approval_required = True

And its execution policy requires:

    proposal_only = True
    command_execution_allowed = False
    file_edit_allowed = False
    approval_granted = False
    auto_execute = False
    auto_retry = False
    auto_patch = False
    auto_fix = False
    auto_commit = False

Therefore, under the current contract:

- a proposal is proposal-only;
- command execution is not allowed by the proposal;
- file editing is not allowed by the proposal;
- approval is not granted automatically;
- automatic execution is disabled;
- automatic retry is disabled;
- automatic patching is disabled;
- automatic fixing is disabled;
- automatic commit is disabled.

These are machine-validated contract boundaries in the current proposal implementation.

## Human-review boundary

Implemented by:

    scripts/ai_proposal_review.py

The current review layer is read-only.

It does not:

- call an AI model;
- grant approval;
- create execution authorization;
- execute suggested commands;
- edit source files;
- retry commands;
- apply patches;
- fix code;
- create commits;
- persist a new review artifact.

Its core distinctions include:

    proposal != approval
    approval != execution
    suggested command != executable authorization
    machine validity != human reviewability

A proposal passing machine validation does not remove the need for human review.

## Source-linkage integrity

The current structured-artifact flow includes source-linkage validation.

The flow is:

    command execution record
        ↓
    task package
        ↓
    AI analysis result
        ↓
    safe proposal

Later artifacts can verify that they originate from the expected earlier source artifact.

The current capability interface reports:

- exact task-package source-linkage verification;
- exact proposal-to-analysis source-linkage verification.

This helps reduce accidental or silent mixing of unrelated evidence and proposals.

Source-linkage verification is not approval and is not execution authorization.

## Evidence integrity

Important evidence includes:

- explicit argv;
- stdout;
- stderr;
- exit code;
- execution timing;
- Git state before execution;
- Git state after execution;
- schema version;
- record type;
- source fingerprints;
- validation outcome.

Do not invent or silently rewrite observed evidence.

Do not describe:

- missing output as present;
- a warning as a pass;
- a non-zero exit code as success;
- an unverified remote as configured;
- a planned capability as implemented.

Actual observed evidence has higher authority than generated narrative.

## Live source of truth

Prefer current factual inspection through:

    ./ai help
    ./ai doctor
    ./ai capabilities
    ./ai status

Also inspect when relevant:

    git status
    git diff
    git log

Static documentation may become outdated.

When documentation disagrees with the live repository, inspect the implementation and current command output before making a claim.

## Read-only inspection actions

Examples of generally read-only repository inspection include:

- reading files;
- searching source code;
- inspecting Git status;
- inspecting Git diff;
- inspecting Git history;
- reading existing stdout;
- reading existing stderr;
- reading existing exit codes;
- inspecting current capabilities;
- inspecting current Workbench status.

Even apparently read-only commands should still be scoped to the intended repository and task.

## Validation commands

Syntax checks, tests, smoke tests, and diagnostic commands are often low risk, but they are not automatically guaranteed to be filesystem read-only.

Some tools may create:

- `__pycache__`;
- cache directories;
- temporary files;
- logs;
- generated artifacts.

Therefore:

- choose checks appropriate to the task;
- understand expected side effects when relevant;
- inspect Git state afterward when needed;
- do not label every test or diagnostic as strictly read-only.

The security policy should describe real effects, not convenient assumptions.

## Controlled file editing

The current structured proposal contract does not authorize file editing:

    file_edit_allowed = False

Future controlled editing may be implemented, but only with explicit boundaries such as:

- allowed repository root;
- allowed file scope;
- maximum changed files;
- exact diff inspection;
- preservation of unrelated user changes;
- targeted validation;
- stop conditions;
- review requirements.

Future file-editing capability must not silently reinterpret a proposal as authorization.

## Unexpected user changes

Unexpected existing changes are a stop-and-inspect condition.

Do not:

- overwrite them;
- discard them;
- hide them;
- silently include them in unrelated work.

Determine whether they belong to the current task.

If they are unrelated:

- preserve them;
- avoid modifying them;
- avoid staging them;
- keep the current logical block separate.

Unexpected changes must not be erased merely to obtain a clean Git status.

## Git security policy

Commit or push only within the repository operator’s explicitly authorized scope and after checks pass.

Stop before genuinely destructive, irreversible, privilege-escalating, credential-sensitive, or materially risky actions.

Do not invent or assume a Git remote URL.

Before a proposed checkpoint commit:

1. inspect Git status;
2. inspect exact staged files;
3. run relevant checks;
4. inspect staged diff where appropriate;
5. ensure unrelated changes are not included;
6. create the commit when the checkpoint is clear, justified, and safe.

Before a future push:

1. inspect configured remotes;
2. verify the exact official remote;
3. verify branch and HEAD;
4. confirm intended push target;
5. proceed when the intended target is clear and the push is ordinary and safe.

A local commit does not by itself establish that a push is intended, correctly targeted, or safe.

## Dangerous Git operations

Do not use:

    git reset --hard
    git push --force

Do not use destructive Git shortcuts merely to make the repository appear clean.

Do not discard user work without explicit, informed authorization.

Future automated agents should block or require exceptional explicit handling for destructive Git operations.

## Sudo policy

The current Workbench does not provide sudo execution as an implemented capability.

Do not use `sudo` merely for convenience.

Any future use of `sudo` requires:

- a separate explicit need;
- a clear explanation;
- understanding of the exact command;
- understanding of expected system-level effects;
- explicit approval.

An ordinary repository task should not silently escalate privileges.

## Filesystem destruction policy

Do not use unsafe `rm -rf` commands.

Do not delete important files without explicit approval.

Do not perform broad deletion based on an unverified path.

Future automation involving deletion should require controls such as:

- repository-root verification;
- exact path resolution;
- scope limits;
- dry-run or preview where practical;
- explicit approval for important deletion.

## Private credential policy

Do not access private SSH keys.

Do not expose secrets, tokens, passwords, private keys, or sensitive credentials in:

- command output;
- reports;
- task packages;
- proposals;
- logs;
- commits;
- documentation.

The current task-package capability includes sensitive-data review markers, but such markers must not be treated as a complete secret-management system.

Sensitive-data detection does not justify exposing the sensitive value.

## Dependency-change policy

Important dependency changes require explicit approval.

Before significant dependency changes:

- explain why the change is needed;
- identify affected files;
- identify expected installation effects;
- identify compatibility risks;
- run appropriate validation;
- inspect the resulting diff.

Do not introduce major dependencies merely for convenience when a simpler existing solution is sufficient.

## Database safety policy

The current repository does not centrally depend on a database.

For future database-related components:

- destructive migrations require explicit approval;
- destructive data operations require explicit approval;
- backup or recovery considerations should be evaluated;
- dependent tests should be run;
- irreversible operations must not be hidden inside generic automation.

A future agent must not treat database destruction as an ordinary retryable action.

## Approval-sensitive actions

Actions requiring explicit approval include:

- important dependency changes;
- destructive database changes;
- deleting important files;
- significant irreversible operations;
- privilege escalation;
- other actions whose consequences extend beyond the currently authorized task.

Approval must be specific enough to understand what action is being authorized.

A broad product goal is not automatically permission for every technical operation.

## Policy versus technical enforcement

This distinction is critical.

Some boundaries are currently enforced by code contracts, including proposal policy fields such as:

    proposal_only = True
    command_execution_allowed = False
    file_edit_allowed = False
    approval_granted = False
    auto_execute = False
    auto_retry = False
    auto_patch = False
    auto_fix = False
    auto_commit = False

Other boundaries are currently repository and workflow policy, including:

- normal safe pushes do not require repeated separate approval when the next action is clear and justified;
- do not use sudo without a separate explicit justified need;
- do not use destructive Git shortcuts;
- do not access private SSH keys;
- preserve unexpected user changes.

Do not falsely claim that a documented policy is technically impossible to violate unless live enforcement actually exists.

Future development should progressively convert important policy-only boundaries into enforceable technical controls where practical.

## Future agent modes

Possible future agent modes include:

### Observe

Intended to:

- inspect;
- analyze;
- run allowed checks;
- avoid repository edits.

### Assist

Intended to:

- inspect;
- analyze;
- prepare or apply explicitly allowed changes;
- run relevant checks;
- show diff;
- stop before approval-sensitive actions.

### Auto

Intended for bounded automation:

- inspect;
- edit within explicit scope;
- validate;
- analyze failures;
- retry within hard limits;
- produce final evidence and report.

These modes are planned concepts and are not currently implemented.

Future modes must not weaken the core boundaries of this policy.

## Future automation constraints

Any future autonomous or semi-autonomous loop should have explicit controls such as:

- maximum iteration count;
- maximum changed-file count;
- allowed repository root;
- explicit task scope;
- command restrictions or equivalent controls;
- timeout limits where appropriate;
- stop conditions;
- unexpected-change detection;
- no automatic sudo;
- no automatic commit by default;
- no automatic push by default;
- no force push;
- no destructive Git reset.

Exact future controls must be implemented and tested before being described as enforced.

## Failure and retry policy

The current core does not implement automatic retry-and-fix behavior.

Current structured policies explicitly use:

    auto_retry = False
    auto_patch = False
    auto_fix = False

For manual or future controlled failure handling:

    capture actual command
        ↓
    inspect stdout
        ↓
    inspect stderr
        ↓
    inspect exit code
        ↓
    inspect relevant Git state
        ↓
    identify justified cause
        ↓
    make the smallest allowed fix
        ↓
    rerun relevant validation

Do not hide the original failure.

Do not claim recovery until the actual rerun succeeds.

Future automatic retry must have hard limits and explicit authorization boundaries.

## Current security checkpoint

At the time this document is first created, the current committed HEAD is:

    c0a9f75 Document Workbench development workflow

The repository branch is:

    main

The working tree was clean before creation of this document.

At that time, no Git remote was configured.

The current structured proposal policy still requires:

    human_review_required = True
    approval_required = True
    proposal_only = True
    command_execution_allowed = False
    file_edit_allowed = False
    approval_granted = False
    auto_execute = False
    auto_retry = False
    auto_patch = False
    auto_fix = False
    auto_commit = False

## Long-term security principle

The long-term goal is not unrestricted autonomy.

The goal is controlled automation with:

- factual evidence;
- explicit scope;
- bounded actions;
- preserved human authority;
- inspectable diffs;
- recoverability;
- clear stop conditions;
- honest capability reporting.

The Workbench should automate mechanical work without silently erasing the distinction between:

    analysis
        ↓
    proposal
        ↓
    approval
        ↓
    execution authorization
        ↓
    execution

Safety boundaries should become more technically enforceable as the system grows.

They must not become weaker merely to make automation appear more powerful.
