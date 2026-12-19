#!/usr/bin/env bash
set -u

SCRIPT_DIR="$(
    cd -- "$(dirname -- "${BASH_SOURCE[0]}")" 2>/dev/null &&
    pwd -P
)"

TASK_RUNNER="$SCRIPT_DIR/ai_task_runner.py"

clipboard_file=""
builder_stdout_file=""
builder_stderr_file=""


emit_cli_error() {
    local exception_type="$1"
    local message="$2"

    python3 - \
        "$exception_type" \
        "$message" \
        <<'PY_TASK_BUILD_PASTE_ERROR' >&2
import json
import sys


exception_type = sys.argv[1]
message = sys.argv[2]


print(
    json.dumps(
        {
            "schema_version": 1,
            "record_type": "task_cli_error",
            "error_category": "execution_error",
            "exception_type": exception_type,
            "message": message,
        },
        ensure_ascii=False,
        separators=(",", ":"),
    )
)
PY_TASK_BUILD_PASTE_ERROR
}


fail_transport() {
    emit_cli_error \
        "ClipboardTransportError" \
        "$1"

    exit 4
}


fail_return_transport() {
    emit_cli_error \
        "ClipboardReturnTransportError" \
        "$1"

    exit 4
}


cleanup() {
    local temp_file

    for temp_file in \
        "$clipboard_file" \
        "$builder_stdout_file" \
        "$builder_stderr_file"
    do
        if [[ -n "$temp_file" ]]; then
            rm -f -- "$temp_file"
        fi
    done
}


trap cleanup EXIT


qdbus_bin="$(
    command -v qdbus 2>/dev/null || true
)"

if [[ -z "$qdbus_bin" ]]; then
    fail_transport \
        "qdbus is required for the KDE Klipper clipboard bridge but was not found."
fi


klipper_services="$(
    "$qdbus_bin" 2>/dev/null \
        | sed 's/^[[:space:]]*//; s/[[:space:]]*$//'
)"

service_list_exit=$?

if \
    [[ "$service_list_exit" -ne 0 ]] \
    || ! printf '%s\n' "$klipper_services" \
        | grep -Fxq 'org.kde.klipper'
then
    fail_transport \
        "KDE Klipper D-Bus service org.kde.klipper is not available."
fi


klipper_methods="$(
    "$qdbus_bin" \
        org.kde.klipper \
        /klipper \
        2>/dev/null
)"

method_list_exit=$?

if \
    [[ "$method_list_exit" -ne 0 ]] \
    || ! printf '%s\n' "$klipper_methods" \
        | grep -Fq 'getClipboardContents'
then
    fail_transport \
        "KDE Klipper clipboard read method getClipboardContents is not available."
fi


if ! printf '%s\n' "$klipper_methods" \
    | grep -Fq 'setClipboardContents'
then
    fail_return_transport \
        "KDE Klipper clipboard write method setClipboardContents is not available."
fi


umask 077

clipboard_file="$(
    mktemp /tmp/linux-ai-workbench-task-build-paste-clipboard-XXXXXX
)"

clipboard_mktemp_exit=$?

if \
    [[ "$clipboard_mktemp_exit" -ne 0 ]] \
    || [[ -z "$clipboard_file" ]]
then
    fail_transport \
        "Unable to create a private temporary clipboard transport file."
fi


builder_stdout_file="$(
    mktemp /tmp/linux-ai-workbench-task-build-paste-stdout-XXXXXX
)"

builder_stdout_mktemp_exit=$?

if \
    [[ "$builder_stdout_mktemp_exit" -ne 0 ]] \
    || [[ -z "$builder_stdout_file" ]]
then
    fail_transport \
        "Unable to create a private temporary task-build stdout file."
fi


builder_stderr_file="$(
    mktemp /tmp/linux-ai-workbench-task-build-paste-stderr-XXXXXX
)"

builder_stderr_mktemp_exit=$?

if \
    [[ "$builder_stderr_mktemp_exit" -ne 0 ]] \
    || [[ -z "$builder_stderr_file" ]]
then
    fail_transport \
        "Unable to create a private temporary task-build stderr file."
fi


"$qdbus_bin" \
    org.kde.klipper \
    /klipper \
    org.kde.klipper.klipper.getClipboardContents \
    >"$clipboard_file" \
    2>/dev/null

clipboard_read_exit=$?

if [[ "$clipboard_read_exit" -ne 0 ]]; then
    fail_transport \
        "Unable to read clipboard text from KDE Klipper."
fi


python3 \
    "$TASK_RUNNER" \
    build \
    -- \
    - \
    <"$clipboard_file" \
    >"$builder_stdout_file" \
    2>"$builder_stderr_file"

builder_exit=$?


if [[ "$builder_exit" -ne 0 ]]; then
    if [[ -s "$builder_stdout_file" ]]; then
        cat "$builder_stdout_file"
    fi

    if [[ -s "$builder_stderr_file" ]]; then
        cat "$builder_stderr_file" >&2
    fi

    exit "$builder_exit"
fi


if [[ ! -s "$builder_stdout_file" ]]; then
    emit_cli_error \
        "TaskBuildPasteError" \
        "Task build returned exit code 0 without canonical TaskSpec output."

    exit 4
fi


if [[ -s "$builder_stderr_file" ]]; then
    cat "$builder_stderr_file" >&2
    exit 4
fi


task_spec_text="$(
    cat "$builder_stdout_file"
)"

"$qdbus_bin" \
    org.kde.klipper \
    /klipper \
    org.kde.klipper.klipper.setClipboardContents \
    "$task_spec_text" \
    >/dev/null \
    2>&1

clipboard_write_exit=$?

if [[ "$clipboard_write_exit" -ne 0 ]]; then
    fail_return_transport \
        "Unable to write canonical TaskSpec to KDE Klipper clipboard."
fi


printf 'TASK BUILD PASTE: SUCCESS\n'
