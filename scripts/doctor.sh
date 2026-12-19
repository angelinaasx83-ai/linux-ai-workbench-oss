#!/usr/bin/env bash
set -u

PASS_COUNT=0
WARN_COUNT=0
FAIL_COUNT=0

pass() {
    printf 'PASS: %s\n' "$1"
    PASS_COUNT=$((PASS_COUNT + 1))
}

warn() {
    printf 'WARN: %s\n' "$1"
    WARN_COUNT=$((WARN_COUNT + 1))
}

fail() {
    printf 'FAIL: %s\n' "$1"
    FAIL_COUNT=$((FAIL_COUNT + 1))
}

info() {
    printf 'INFO: %s\n' "$1"
}

SCRIPT_DIR="$(
    cd -- "$(dirname -- "${BASH_SOURCE[0]}")" 2>/dev/null &&
    pwd -P
)"

REPO_ROOT="$(
    cd -- "$SCRIPT_DIR/.." 2>/dev/null &&
    pwd -P
)"

printf 'Linux AI Workbench doctor\n'
printf 'Repository: %s\n\n' "$REPO_ROOT"

if [[ -x "$REPO_ROOT/ai" ]]; then
    pass "./ai entrypoint is present and executable."
else
    fail "./ai entrypoint is missing or not executable."
fi

if command -v git >/dev/null 2>&1; then
    pass "Git is available."

    actual_root="$(
        git -C "$REPO_ROOT" rev-parse --show-toplevel 2>/dev/null || true
    )"

    if [[ "$actual_root" == "$REPO_ROOT" ]]; then
        pass "Repository root is a valid Git work tree."
    else
        fail "Repository root is not the expected Git work tree."
    fi

    head_line="$(
        git -C "$REPO_ROOT" log -1 --oneline 2>/dev/null || true
    )"

    if [[ -n "$head_line" ]]; then
        pass "Git HEAD is available."
        info "HEAD: $head_line"
    else
        fail "Git HEAD is unavailable."
    fi

    remote_lines="$(
        git -C "$REPO_ROOT" remote -v 2>/dev/null || true
    )"

    if [[ -n "$remote_lines" ]]; then
        pass "At least one Git remote is configured."
    else
        warn "No Git remote is configured yet."
    fi
else
    fail "Git is not available."
fi

PYTHON_BIN=""

if [[ -x "$REPO_ROOT/.venv/bin/python" ]]; then
    PYTHON_BIN="$REPO_ROOT/.venv/bin/python"
elif command -v python3 >/dev/null 2>&1; then
    PYTHON_BIN="python3"
elif command -v python >/dev/null 2>&1; then
    PYTHON_BIN="python"
fi

if [[ -n "$PYTHON_BIN" ]]; then
    python_version="$("$PYTHON_BIN" --version 2>&1)"
    pass "Python is available."
    info "Python: $python_version"
    info "Interpreter: $PYTHON_BIN"
else
    fail "Python is not available."
fi

core_modules=(
    "scripts/ai_command_record.py"
    "scripts/ai_task_package.py"
    "scripts/ai_execution_pipeline.py"
    "scripts/ai_analysis_result.py"
    "scripts/ai_proposal.py"
    "scripts/ai_proposal_review.py"
)

if [[ -f "$REPO_ROOT/scripts/ai_background.py" ]] && grep -Fq './ai background create <job.json|->' "$REPO_ROOT/ai"; then
    pass "Bounded background planning module and CLI route are present."
else
    fail "Bounded background planning module or CLI route is missing."
fi

missing_core=()

for path in "${core_modules[@]}"; do
    if [[ ! -f "$REPO_ROOT/$path" ]]; then
        missing_core+=("$path")
    fi
done

if [[ "${#missing_core[@]}" -eq 0 ]]; then
    pass "All 6 universal AI core modules are present."
else
    fail "One or more universal AI core modules are missing."

    for path in "${missing_core[@]}"; do
        printf '  MISSING: %s\n' "$path"
    done
fi

core_tests=(
    "scripts/test_ai_command_record.py"
    "scripts/test_ai_task_package.py"
    "scripts/test_ai_execution_pipeline.py"
    "scripts/test_ai_analysis_result.py"
    "scripts/test_ai_proposal.py"
    "scripts/test_ai_proposal_review.py"
)

missing_tests=()

for path in "${core_tests[@]}"; do
    if [[ ! -f "$REPO_ROOT/$path" ]]; then
        missing_tests+=("$path")
    fi
done

if [[ "${#missing_tests[@]}" -eq 0 ]]; then
    pass "All 6 universal AI core test modules are present."
else
    fail "One or more universal AI core test modules are missing."

    for path in "${missing_tests[@]}"; do
        printf '  MISSING: %s\n' "$path"
    done
fi

fusion_modules=(
    "scripts/ai_fusion_session.py"
    "scripts/ai_context_compiler.py"
    "scripts/ai_fusion_feedback.py"
    "scripts/ai_goal_controller.py"
    "scripts/ai_blocker_recovery.py"
)

fusion_tests=(
    "scripts/test_ai_fusion_session.py"
    "scripts/test_ai_context_compiler.py"
    "scripts/test_ai_fusion_feedback.py"
    "scripts/test_ai_goal_controller.py"
    "scripts/test_ai_blocker_recovery.py"
)

runtime_modules=(
    "scripts/ai_coding_agent_runtime.py"
    "scripts/ai_provider_claude.py"
    "scripts/ai_provider_codex.py"
    "scripts/ai_provider_process.py"
    "scripts/ai_provider_gemini_cli.py"
    "scripts/ai_provider_grok.py"
)

runtime_tests=(
    "scripts/test_ai_coding_agent_runtime.py"
    "scripts/test_ai_coding_agent_runtime_p16.py"
)

missing_runtime=()
for path in "${runtime_modules[@]}" "${runtime_tests[@]}"; do
    if [[ ! -f "$REPO_ROOT/$path" ]]; then
        missing_runtime+=("$path")
    fi
done

if [[ "${#missing_runtime[@]}" -eq 0 ]] && grep -Fq 'codex|claude|gemini|grok' "$REPO_ROOT/ai"; then
    pass "Multi-provider coding-agent runtime modules, tests, and CLI dispatch are present."
else
    fail "Multi-provider coding-agent runtime modules, tests, or CLI dispatch are missing."
    for path in "${missing_runtime[@]}"; do
        printf '  MISSING: %s\n' "$path"
    done
fi

missing_fusion=()
for path in "${fusion_modules[@]}" "${fusion_tests[@]}"; do
    if [[ ! -f "$REPO_ROOT/$path" ]]; then
        missing_fusion+=("$path")
    fi
done

if \
    [[ "${#missing_fusion[@]}" -eq 0 ]] \
    && grep -Fq './ai develop goal <contract.json|->' "$REPO_ROOT/ai" \
    && grep -Fq './ai develop recovery plan <request.json|->' "$REPO_ROOT/ai"
then
    pass "Fusion development modules, tests, and CLI route are present."
else
    fail "Fusion development modules, tests, or CLI route are missing."
    for path in "${missing_fusion[@]}"; do
        printf '  MISSING: %s\n' "$path"
    done
fi

integration_assets=(
    "scripts/ai_integration.py"
    "scripts/test_ai_integration.py"
    "docs/INTEGRATIONS.md"
    "prompts/builder.md"
    "prompts/reviewer.md"
    "prompts/recovery.md"
    "prompts/handoff.md"
    ".ai/skills/integration-doctor/skill.json"
    ".ai/skills/fusion-builder/skill.json"
    ".ai/skills/fusion-reviewer/skill.json"
    ".ai/skills/fusion-recovery/skill.json"
    ".ai/skills/fusion-handoff/skill.json"
)

missing_integrations=()
for path in "${integration_assets[@]}"; do
    if [[ ! -f "$REPO_ROOT/$path" ]]; then
        missing_integrations+=("$path")
    fi
done

if \
    [[ "${#missing_integrations[@]}" -eq 0 ]] \
    && grep -Fq './ai integrate doctor [codex|claude|gemini|grok] [--json]' "$REPO_ROOT/ai"
then
    pass "P18.1 integration doctor, guide, prompts, skills, tests, and CLI route are present."
else
    fail "P18.1 integration assets or CLI route are missing."
    for path in "${missing_integrations[@]}"; do
        printf '  MISSING: %s\n' "$path"
    done
fi

if [[ -x "$REPO_ROOT/.venv/bin/python" ]]; then
    info "Local virtual environment detected."
else
    info "No local .venv detected; it is not required by the current core."
fi

printf '\nSummary: %d passed, %d warnings, %d failed\n' \
    "$PASS_COUNT" \
    "$WARN_COUNT" \
    "$FAIL_COUNT"

if [[ "$FAIL_COUNT" -ne 0 ]]; then
    printf 'NOT READY: doctor found critical failures.\n'
    exit 1
fi

printf 'READY: core Workbench foundation is healthy.\n'
exit 0
