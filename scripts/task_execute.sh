#!/usr/bin/env bash

set -u

SCRIPT_DIR="$(
    cd -- "$(dirname -- "${BASH_SOURCE[0]}")" \
        && pwd
)"

PROJECT_ROOT="$(
    cd -- "$SCRIPT_DIR/.." \
        && pwd
)"

if [[ "$#" -ne 1 ]]; then
    printf 'ERROR: task_execute.sh requires exactly one <intent.json|-> input.\n' >&2
    printf 'Usage: task_execute.sh <intent.json|->\n' >&2
    exit 2
fi

intent_input="$1"

task_file=""
builder_stderr_file=""

cleanup() {
    if [[ -n "$task_file" ]]; then
        rm -f -- "$task_file"
    fi

    if [[ -n "$builder_stderr_file" ]]; then
        rm -f -- "$builder_stderr_file"
    fi
}

fail_infrastructure() {
    local message="$1"

    printf 'ERROR: %s\n' "$message" >&2
    exit 4
}

trap cleanup EXIT

task_file="$(
    mktemp /tmp/linux-ai-workbench-task-execute-task-XXXXXX
)"
task_mktemp_exit=$?

if [[ \
    "$task_mktemp_exit" -ne 0 \
    || -z "$task_file"
]]; then
    fail_infrastructure \
        "Unable to create a private temporary canonical TaskSpec file."
fi

builder_stderr_file="$(
    mktemp /tmp/linux-ai-workbench-task-execute-build-stderr-XXXXXX
)"
builder_stderr_mktemp_exit=$?

if [[ \
    "$builder_stderr_mktemp_exit" -ne 0 \
    || -z "$builder_stderr_file"
]]; then
    fail_infrastructure \
        "Unable to create a private temporary task-build stderr file."
fi

"$PROJECT_ROOT/ai" \
    task \
    build \
    "$intent_input" \
    >"$task_file" \
    2>"$builder_stderr_file"

builder_exit=$?

if [[ "$builder_exit" -ne 0 ]]; then
    if [[ -s "$task_file" ]]; then
        cat -- "$task_file"
    fi

    if [[ -s "$builder_stderr_file" ]]; then
        cat -- "$builder_stderr_file" >&2
    fi

    exit "$builder_exit"
fi

if [[ ! -s "$task_file" ]]; then
    fail_infrastructure \
        "Task build returned exit code 0 without canonical TaskSpec output."
fi

if [[ -s "$builder_stderr_file" ]]; then
    cat -- "$builder_stderr_file" >&2
    fail_infrastructure \
        "Task build returned exit code 0 with unexpected stderr output."
fi

"$PROJECT_ROOT/ai" \
    task \
    run \
    "$task_file"

runner_exit=$?

exit "$runner_exit"
