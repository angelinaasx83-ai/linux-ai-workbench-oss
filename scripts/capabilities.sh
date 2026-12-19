#!/usr/bin/env bash
set -u

SCRIPT_DIR="$(
    cd -- "$(dirname -- "${BASH_SOURCE[0]}")" 2>/dev/null &&
    pwd -P
)"

REPO_ROOT="$(
    cd -- "$SCRIPT_DIR/.." 2>/dev/null &&
    pwd -P
)"

has_file() {
    [[ -f "$REPO_ROOT/$1" ]]
}

has_executable() {
    [[ -x "$REPO_ROOT/$1" ]]
}

implemented=()
unavailable=()

if has_executable "ai"; then
    implemented+=("CLI entrypoint: ./ai")
fi

if has_executable "scripts/doctor.sh"; then
    implemented+=("Health diagnostics: ./ai doctor")
fi

if has_executable "scripts/capabilities.sh"; then
    implemented+=("Factual capability inspection: ./ai capabilities")
fi

if has_executable "scripts/selftest.sh"; then
    implemented+=("Isolated real end-to-end self-test: ./ai selftest")
fi

if \
    has_executable "examples/first-success/run.sh" \
    && has_file "FIRST_SUCCESS.md" \
    && has_file "examples/first-success/intent.template.json"
then
    implemented+=("Canonical provider-free first-success example: ./examples/first-success/run.sh")
fi

if \
    has_executable "ai" \
    && has_file "scripts/upgrade.py" \
    && grep -Fq './ai upgrade' "$REPO_ROOT/ai"
then
    implemented+=("Safe existing-clone upgrade and recovery: ./ai upgrade")
fi

if \
    has_executable "scripts/provider_status.sh" \
    && has_file "scripts/ai_provider_gateway.py" \
    && has_file "scripts/ai_provider_codex.py" \
    && has_file "scripts/ai_provider_claude.py" \
    && has_file "scripts/ai_provider_ollama.py" \
    && has_file "scripts/ai_provider_gemini.py" \
    && grep -Fq './ai provider status' "$REPO_ROOT/ai" \
    && grep -Fq './ai provider gemini <request.json|->' "$REPO_ROOT/ai"
then
    implemented+=("Provider-neutral capability and readiness inspection: ./ai provider status [provider-id] [--json]")
    implemented+=("Canonical provider capability contract with fail-closed gateway invocation")
    implemented+=("Codex CLI provider adapter: bounded workflow, repository answer and repository plan")
    implemented+=("Claude Code CLI provider adapter: bounded workflow, repository answer and repository plan")
    implemented+=("Ollama local provider adapter: bounded workflow, repository answer and repository plan")
    implemented+=("Gemini API provider with structured output: ./ai provider gemini <request.json|->")
fi
if \
    has_file "scripts/ai_coding_agent_runtime.py" \
    && has_file "scripts/ai_provider_gemini_cli.py" \
    && has_file "scripts/ai_provider_grok.py" \
    && has_file "scripts/ai_provider_process.py" \
    && has_file "scripts/test_ai_coding_agent_runtime.py" \
    && has_file "scripts/test_ai_coding_agent_runtime_p16.py" \
    && grep -Fq './ai provider runtime {profile|probe} [codex|claude|gemini|grok]' "$REPO_ROOT/ai"
then
    implemented+=("Provider-neutral coding-agent runtime contract: ./ai provider runtime")
    implemented+=("Codex coding-agent runtime adapter: grounded proposal-only contribution, factual profile/probe, structured result and offline-testable evidence")
    implemented+=("Claude, Gemini and Grok coding-agent runtime adapters: exact dispatch, bounded proposal-only CLI contributions and offline-testable readiness")
    implemented+=("Coding runtime continuation/session, usage and cost are explicitly unavailable in ephemeral proposal-only mode")
fi

if \
    has_file "scripts/ai_fusion_session.py" \
    && has_file "scripts/ai_context_compiler.py" \
    && has_file "scripts/ai_fusion_feedback.py" \
    && has_file "scripts/test_ai_fusion_session.py" \
    && has_file "scripts/test_ai_context_compiler.py" \
    && has_file "scripts/test_ai_fusion_feedback.py" \
    && grep -Fq './ai develop goal <contract.json|->' "$REPO_ROOT/ai"
then
    implemented+=("Approval-bound Fusion development: ./ai develop {goal|start|continue|status}")
    implemented+=("Full-rehydrate task context, aggregate ceilings, canonical Workflow execution, proof, and factual feedback")
fi

if \
    has_file "scripts/ai_goal_controller.py" \
    && has_file "scripts/test_ai_goal_controller.py" \
    && grep -Fq './ai develop plan <goal-plan.json|->' "$REPO_ROOT/ai"
then
    implemented+=("Approval-bound goal-to-milestone delivery: ./ai develop {plan|run|resume|status}")
fi

if \
    has_file "scripts/ai_blocker_recovery.py" \
    && has_file "scripts/test_ai_blocker_recovery.py" \
    && grep -Fq './ai develop recovery plan <request.json|->' "$REPO_ROOT/ai"
then
    implemented+=("Blocker recovery with isolated candidate evidence and explicit result selection: ./ai develop recovery {plan|run|resume|status}")
fi


if \
    has_file "scripts/ai_provider_benchmark.py" \
    && has_file "scripts/ai_provider_routing.py" \
    && has_file "benchmarks/provider-routing-v1.json" \
    && grep -Fq './ai provider benchmark <request.json|->' "$REPO_ROOT/ai" \
    && grep -Fq './ai provider route <request.json|->' "$REPO_ROOT/ai"
then
    implemented+=("Checked-in provider task benchmarks: ./ai provider benchmark <request.json|->")
    implemented+=("Benchmark-driven provider routing with hard policy filters: ./ai provider route <request.json|->")
fi

if \
    has_file "scripts/ai_fusion_benchmark.py" \
    && has_file "scripts/test_ai_fusion_benchmark.py" \
    && has_file "benchmarks/fusion-amplification-v1.json" \
    && grep -Fq './ai benchmark fusion list [--json]' "$REPO_ROOT/ai" \
    && grep -Fq './ai benchmark fusion run <scenario|file>' "$REPO_ROOT/ai"
then
    implemented+=("Matched agent-alone versus Fusion evidence benchmarks: ./ai benchmark fusion {list|run|compare|report}")
    implemented+=("Exact-head retained worktree envelopes with factual metrics, canonical digests, and no provider invocation")
fi

if \
    has_file "scripts/ai_capability_benchmark.py" \
    && has_file "scripts/test_ai_capability_benchmark.py" \
    && has_file "benchmarks/coding-agent-capability-v1.json" \
    && grep -Fq './ai provider capability-benchmark <request.json|->' "$REPO_ROOT/ai"
then
    implemented+=("Coding-agent capability benchmarks (declared profile vs observed probe): ./ai provider capability-benchmark <request.json|->")
fi

if \
    has_file "scripts/ai_provider_handoff.py" \
    && has_file "scripts/test_ai_provider_handoff.py" \
    && grep -Fq './ai provider handoff <request.json|->' "$REPO_ROOT/ai"
then
    implemented+=("Grounded cross-model handoff packets (context/evidence transfer only): ./ai provider handoff <request.json|->")
fi

if has_executable "scripts/task_paste.sh"; then
    implemented+=("Clipboard TaskSpec execution bridge: ./ai task paste")
    implemented+=("Automatic compact proof-package return for exit 0/1 and diagnostic-package return for exit 2/3: ./ai task paste --return")
fi

if has_executable "scripts/task_build_paste.sh"; then
    implemented+=("Clipboard bounded-intent TaskSpec construction bridge: ./ai task build-paste")
fi

if has_executable "scripts/task_execute.sh"; then
    implemented+=("Bounded intent-to-proof execution bridge: ./ai task execute <intent.json|->")
fi

if has_executable "scripts/task_execute_paste.sh"; then
    implemented+=("Clipboard bounded-intent execution bridge: ./ai task execute-paste")
    implemented+=("Automatic compact proof-package return for exit 0/1 and diagnostic-package return for exit 2/3: ./ai task execute-paste --return")
fi

if     has_executable "ai"     && has_file "scripts/ai_task_verify.py"     && grep -Fq         './ai task verify <capsule-dir>'         "$REPO_ROOT/ai"
then
    implemented+=("Deterministic TaskSpec proof verification: ./ai task verify <capsule-dir>")
fi

if has_executable "scripts/status.sh"; then
    implemented+=("Read-only repository and Workbench state inspection: ./ai status")
fi

if has_executable "scripts/context.sh"; then
    implemented+=("Compact factual AI handoff context: ./ai context")
fi

if has_executable "scripts/handoff.sh"; then
    implemented+=("Ready-to-paste AI chat continuation handoff: ./ai handoff")
fi

if has_file "scripts/ai_task_runner.py"; then
    implemented+=("TaskSpec v1 bounded execution: ./ai task run <task.json|->")
    implemented+=("TaskSpec input from JSON file")
    implemented+=("Strict repository baseline verification")
    implemented+=("Safe target-file identity checks")
    implemented+=("Bounded unified-diff validation")
    implemented+=("Bounded automatic patch application")
    implemented+=("Bounded exact-text replacement with unique exact-match enforcement")
    implemented+=("Supported bounded edit primitives: unified_diff and exact_text_replace")
    implemented+=("Exact acceptance-command execution with stdout/stderr evidence")
    implemented+=("Deterministic terminal outcomes: DONE_SUCCESS or ACCEPTANCE_FAILED")
    implemented+=("Proof-carrying report generation: report.json and digest.md")
    implemented+=("Recoverable task capsules with atomic state and append-only journal")
fi

if \
    has_executable "ai" \
    && has_file "scripts/ai_workflow_runner.py" \
    && grep -Fq './ai workflow run <workflow.json|->' "$REPO_ROOT/ai"
then
    implemented+=("Bounded multi-step TaskSpec workflow execution: ./ai workflow run <workflow.json|->")
    implemented+=("Maximum 3 ordered steps with stop-on-failure and optional proof verification")
    implemented+=("Bounded multi-file workflow adapter: up to 3 distinct files with aggregate changed-file and proof evidence")
fi

if has_executable "ai" && has_file "scripts/ai_workflow_runner.py" && grep -Fq './ai workflow build <goal.json|->' "$REPO_ROOT/ai" && grep -Fq './ai workflow execute <goal.json|->' "$REPO_ROOT/ai" && grep -Fq 'def build_bounded_workflow(' "$REPO_ROOT/scripts/ai_workflow_runner.py"; then
    implemented+=("Goal -> bounded workflow construction: ./ai workflow build <goal.json|->")
    implemented+=("Goal -> bounded workflow execution: ./ai workflow execute <goal.json|->")
fi

if has_executable "ai" && has_file "scripts/ai_agent_runner.py" && has_file "scripts/ai_provider_gateway.py" && grep -Fq './ai agent plan <request.json|->' "$REPO_ROOT/ai" && grep -Fq './ai agent execute <request.json|->' "$REPO_ROOT/ai" && grep -Fq './ai agent execute-retry <request.json|->' "$REPO_ROOT/ai"; then
    implemented+=("Provider-gateway-backed bounded workflow planning: ./ai agent plan <request.json|->")
    implemented+=("Provider-gateway-backed bounded workflow execution: ./ai agent execute <request.json|->")
    implemented+=("One controlled failure-evidence retry/fix: ./ai agent execute-retry <request.json|->")
fi

if has_executable "ai" && has_file "scripts/ai_agent_loop.py" && grep -Fq './ai agent run [--provider <provider-id>] <goal|->' "$REPO_ROOT/ai"; then
    implemented+=("Unified interactive goal-to-result loop: ./ai agent run [--provider <provider-id>] <goal|->")
    implemented+=("Canonical context -> provider proposal -> preview -> confirmation -> workflow -> acceptance/proof composition")
fi

if has_executable "ai" && has_file "scripts/ai_agent_recovery.py" && grep -Fq './ai agent continue <run-reference> <correction|->' "$REPO_ROOT/ai"; then
    implemented+=("Evidence-bound single guided correction: ./ai agent continue <run-reference> <correction|->")
fi

if has_executable "ai" && has_file "scripts/ai_agent_repair.py" && grep -Fq './ai agent repair <run-reference>' "$REPO_ROOT/ai"; then
    implemented+=("Evidence-driven one-attempt automatic test-fix repair: ./ai agent repair <run-reference>")
fi

if has_executable "ai" && has_file "scripts/ai_parallel_runner.py" && grep -Fq './ai parallel run <request.json|->' "$REPO_ROOT/ai"; then
    implemented+=("Confirmed concurrent isolated-worktree tasks: ./ai parallel run <request.json|->")
    implemented+=("Two or three named branches and linked worktrees from one exact HEAD with preserved review evidence")
fi

if \
    has_executable "ai" \
    && has_file "scripts/ai_github_bridge.py" \
    && has_file "scripts/ai_external_tool.py" \
    && grep -Fq './ai github issue <issue-ref>' "$REPO_ROOT/ai" \
    && grep -Fq './ai github pr-publish <request.json|->' "$REPO_ROOT/ai"
then
    implemented+=("Read-only GitHub issue intake via system gh: ./ai github issue <issue-ref>")
    implemented+=("Confirmed draft GitHub PR publication via system gh: ./ai github pr-publish <request.json|->")
    implemented+=("Minimal deterministic external-tool bridge with fixed argv, timeout and output bounds")
fi

if \
    has_executable "ai" \
    && has_file "scripts/ai_tool_call.py" \
    && has_file "scripts/ai_github_bridge.py" \
    && has_file "scripts/ai_external_tool.py" \
    && grep -Fq './ai tool call <request.json|->' "$REPO_ROOT/ai"
then
    implemented+=("Bounded tool calling with strict allowlist: ./ai tool call <request.json|->")
    implemented+=("Allowlisted read-only tool github.issue.read via existing GitHub issue bridge")
fi

if has_executable "ai" && has_file "scripts/ai_repository_intelligence.py"; then
    implemented+=("Deterministic symbol-aware repository map: ./ai repo map [<query>] [--json]")
    implemented+=("Read-only repository-grounded answers: ./ai ask [--provider <provider-id>] <question|->")
    implemented+=("Read-only repository-grounded implementation plans: ./ai plan [--provider <provider-id>] <goal|->")
fi

if has_executable "ai" && has_file "scripts/ai_sessions.py"; then
    implemented+=("Persistent repository-local ask/plan sessions: ./ai session")
    implemented+=("Bounded factual session resume with repository HEAD refresh")
fi

if has_executable "ai" && has_file "scripts/ai_skills.py" && has_file ".ai/skills/repository-architecture/skill.json"; then
    implemented+=("Checked-in repository skills and playbooks: ./ai skill")
    implemented+=("Read-only, bounded argv verification and confirmed canonical agent skill modes")
fi

if \
    has_executable "ai" \
    && has_file "scripts/ai_integration.py" \
    && has_file "docs/INTEGRATIONS.md" \
    && has_file "prompts/builder.md" \
    && has_file "prompts/reviewer.md" \
    && has_file "prompts/recovery.md" \
    && has_file "prompts/handoff.md" \
    && has_file ".ai/skills/integration-doctor/skill.json" \
    && has_file ".ai/skills/fusion-builder/skill.json" \
    && has_file ".ai/skills/fusion-reviewer/skill.json" \
    && has_file ".ai/skills/fusion-recovery/skill.json" \
    && has_file ".ai/skills/fusion-handoff/skill.json" \
    && grep -Fq './ai integrate doctor [codex|claude|gemini|grok] [--json]' "$REPO_ROOT/ai"
then
    implemented+=("Secret-safe Codex, Claude, Gemini and Grok integration readiness: ./ai integrate doctor")
    implemented+=("Provider onboarding guide and reusable builder/reviewer/recovery/handoff prompts: ./ai integrate guide|prompt")
    implemented+=("Checked-in P18.1 integration workflow skills: ./ai integrate skills")
fi

if \
    has_executable "ai" \
    && has_file "scripts/ai_integration.py" \
    && has_file "scripts/test_ai_integration_pack.py" \
    && grep -Fq './ai integrate discover [codex|claude|gemini|grok] [--json]' "$REPO_ROOT/ai" \
    && grep -Fq './ai integrate onboard <provider-id> [--json]' "$REPO_ROOT/ai" \
    && grep -Fq './ai integrate pack validate <pack.json|->' "$REPO_ROOT/ai"
then
    implemented+=("Deterministic secret-safe model integration discovery: ./ai integrate discover")
    implemented+=("Factual registered and new-runtime onboarding paths: ./ai integrate onboard")
    implemented+=("Digest-linked portable integration pack export and validation: ./ai integrate pack")
fi

if \
    has_executable "ai" \
    && has_file "scripts/ai_mission.py" \
    && has_file "prompts/workbench-client.md" \
    && has_file "schemas/workbench-model-response-v1.json" \
    && has_file ".ai/skills/workbench-client/skill.json" \
    && grep -Fq './ai mission start <goal>' "$REPO_ROOT/ai"
then
    implemented+=("Natural-text persisted development missions: ./ai mission start|status|next|resume|pause|report")
    implemented+=("Universal Model Access Kit: ./ai mission instructions|model-pack|provider-command|invoke|ingest|handoff")
    implemented+=("Native Grok mission bridge: ./ai mission provider-command|invoke (Grok Build headless JSON)")
    implemented+=("Manual prompt/file mode and explicit native-provider launch guidance with proposal-only authority")
fi

if has_executable "ai" && has_file "scripts/ai_background.py" && grep -Fq './ai background create <job.json|->' "$REPO_ROOT/ai"; then
    implemented+=("Bounded repository-local plan-only background jobs: ./ai background")
    implemented+=("Deterministic repository-local background notifications with one-shot tick scheduling")
fi

if \
    has_executable "ai" \
    && has_file "scripts/ai_product_factory.py" \
    && grep -Fq './ai project create <brief.json|->' "$REPO_ROOT/ai"
then
    implemented+=("Product Factory new-project bootstrap: ./ai project create <brief.json|->")
    implemented+=("Deterministic preview and explicit yes confirmation before separate GitHub repository creation")
fi

if \
    has_executable "ai" \
    && has_file "scripts/ai_product_mvp.py" \
    && grep -Fq './ai project specify <request.json|->' "$REPO_ROOT/ai"
then
    implemented+=("Product Factory MVP specify: ./ai project specify <request.json|->")
    implemented+=("Grounded MVP specification, architecture, vertical slice, and ordered work plan after explicit yes confirmation")
fi

if \
    has_executable "ai" \
    && has_file "scripts/ai_product_portfolio.py" \
    && grep -Fq './ai project list <request.json|->' "$REPO_ROOT/ai" \
    && grep -Fq './ai project resume <request.json|->' "$REPO_ROOT/ai"
then
    implemented+=("Product Factory portfolio list: ./ai project list <request.json|->")
    implemented+=("Product Factory project resume: ./ai project resume <request.json|->")
    implemented+=("Bounded local portfolio discovery and single-project Memory resume without mutation or network")
fi

if \
    has_executable "ai" \
    && has_file "scripts/ai_role_workflow.py" \
    && grep -Fq './ai roles preview <request.json|->' "$REPO_ROOT/ai" \
    && grep -Fq './ai roles run <preview.json|-> <approval.json|->' "$REPO_ROOT/ai"
then
    implemented+=("Role-based architect/builder/reviewer workflows: ./ai roles preview <request.json|->")
    implemented+=("Digest-bound approved role workflow execution: ./ai roles run <preview.json|-> <approval.json|->")
    implemented+=("Grounded handoffs with existing proposal preview, approval, workflow runner, acceptance and proof")
fi

if \
    has_executable "ai" \
    && has_file "scripts/ai_bounded_operations.py" \
    && grep -Fq './ai operations preview <request.json|->' "$REPO_ROOT/ai" \
    && grep -Fq './ai operations run <preview.json|-> <approval.json|->' "$REPO_ROOT/ai"
then
    implemented+=("Bounded multi-workflow operations preview: ./ai operations preview <request.json|->")
    implemented+=("Isolated concurrent operation run with approval and timing gates: ./ai operations run <preview.json|-> <approval.json|->")
    implemented+=("Declared-path independence, conflict-readiness analysis, and no automatic merge/cleanup")
fi

if \
    has_file "scripts/ai_task_runner.py" \
    && grep -Fq \
        'def build_bounded_task_spec(' \
        "$REPO_ROOT/scripts/ai_task_runner.py"
then
    implemented+=("Canonical bounded TaskSpec construction from explicit task intent")
fi

if \
    has_executable "ai" \
    && has_file "scripts/ai_task_runner.py" \
    && grep -Fq \
        './ai task build <intent.json|->' \
        "$REPO_ROOT/ai" \
    && grep -Fq \
        'def build_bounded_task_spec(' \
        "$REPO_ROOT/scripts/ai_task_runner.py"
then
    implemented+=("User-facing bounded TaskSpec construction: ./ai task build <intent.json|->")
fi

if \
    has_executable "ai" \
    && has_executable "scripts/selftest.sh" \
    && grep -Fq \
        'task build -' \
        "$REPO_ROOT/scripts/selftest.sh" \
    && grep -Fq \
        'task run "$task_json"' \
        "$REPO_ROOT/scripts/selftest.sh"
then
    implemented+=("Self-test dogfoods the user-facing task build -> task run chain")
fi

if \
    has_file "scripts/ai_task_runner.py" \
    && grep -Fq \
        'stdin_text = sys.stdin.read()' \
        "$REPO_ROOT/scripts/ai_task_runner.py"
then
    implemented+=("TaskSpec input from stdin: ./ai task run -")
fi

if has_file "scripts/ai_command_record.py"; then
    implemented+=("Explicit command execution record")
    implemented+=("Separate stdout capture")
    implemented+=("Separate stderr capture")
    implemented+=("Exit-code capture")
    implemented+=("Execution timing capture")
    implemented+=("Git state capture before and after command execution")
fi

if has_file "scripts/ai_task_package.py"; then
    implemented+=("Validated AI-readable task-package creation")
    implemented+=("Deterministic bounded stdout/stderr projection")
    implemented+=("Sensitive-data review markers")
fi

if has_file "scripts/ai_execution_pipeline.py"; then
    implemented+=("Single-command execution-to-task-package pipeline")
fi

if has_file "scripts/ai_analysis_result.py"; then
    implemented+=("Structured AI analysis-result validation")
    implemented+=("Exact task-package source-linkage verification")
fi

if has_file "scripts/ai_proposal.py"; then
    implemented+=("Structured safe AI proposal validation")
    implemented+=("Exact proposal-to-analysis source-linkage verification")
fi

if has_file "scripts/ai_proposal_review.py"; then
    implemented+=("Read-only human proposal review projection")
fi

if has_executable "ai" && has_file "scripts/ai_proposal_approval.py" && grep -Fq './ai proposal preview <workflow.json|->' "$REPO_ROOT/ai"; then
    implemented+=("Deterministic bounded workflow proposal preview: ./ai proposal preview <workflow.json|->")
    implemented+=("Exact digest-bound human approval evidence with no execution: ./ai proposal approve <preview.json|-> <exact-preview-digest>")
fi

if has_executable "ai" && has_file "scripts/ai_policy_registry.py" && grep -Fq './ai policy list' "$REPO_ROOT/ai"; then
    implemented+=("Canonical deterministic policy and risk-class registry: ./ai policy list")
    implemented+=("Read-only registered policy lookup: ./ai policy lookup <policy-id>")
fi

if has_executable "ai" && has_file "scripts/ai_workflow_profile.py" && grep -Fq './ai profile match <profile-id> <workflow.json|->' "$REPO_ROOT/ai"; then
    implemented+=("Trusted low-risk workflow profile inspection: ./ai profile list")
    implemented+=("Deterministic read-only workflow profile matching: ./ai profile match <profile-id> <workflow.json|->")
fi

unavailable+=("Autonomous coding-agent loop")
unavailable+=("Automatic repository-wide file discovery for task execution")
unavailable+=("Autonomous repository-wide source-file editing outside explicit TaskSpec bounds")
unavailable+=("Multiple target files per TaskSpec")
unavailable+=("Multiple acceptance commands per TaskSpec")
unavailable+=("Unbounded automatic retry-and-fix loop")
unavailable+=("Automatic test-selection engine")
unavailable+=("Automatic commit by task runner")
unavailable+=("Automatic push by task runner")
unavailable+=("sudo execution")
unavailable+=("Direct API bridge to GPT, Grok, or another remote model")

printf 'Linux AI Workbench capabilities\n'
printf 'Repository: %s\n\n' "$REPO_ROOT"

printf 'Implemented and detected:\n'

if [[ "${#implemented[@]}" -eq 0 ]]; then
    printf '  - None detected.\n'
else
    for item in "${implemented[@]}"; do
        printf '  - %s\n' "$item"
    done
fi

printf '\nNot currently implemented or available through ./ai:\n'

for item in "${unavailable[@]}"; do
    printf '  - %s\n' "$item"
done

printf '\nImportant boundary:\n'
printf '  Capabilities are reported from files and executable components\n'
printf '  currently detected in this repository.\n'
printf '  Planned features are not reported as implemented capabilities.\n'
