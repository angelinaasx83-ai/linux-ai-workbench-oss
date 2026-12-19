#!/usr/bin/env bash
set -u

SCRIPT_DIR="$(
    cd -- "$(dirname -- "${BASH_SOURCE[0]}")" 2>/dev/null &&
    pwd -P
)"

PROJECT_ROOT="$(
    cd -- "$SCRIPT_DIR/.." \
        && pwd
)"

source "$SCRIPT_DIR/task_clipboard_return.sh"


return_mode=0

if [[ "$#" -gt 1 ]]; then
    printf 'ERROR: task execute-paste accepts only the optional --return flag.\n' >&2
    printf 'Usage: ./ai task execute-paste [--return]\n' >&2
    exit 2
fi

if [[ "$#" -eq 1 ]]; then
    if [[ "$1" != "--return" ]]; then
        printf 'ERROR: task execute-paste accepts only the optional --return flag.\n' >&2
        printf 'Usage: ./ai task execute-paste [--return]\n' >&2
        exit 2
    fi

    return_mode=1
fi


emit_cli_error() {
    local exception_type="$1"
    local message="$2"

    python3 - \
        "$exception_type" \
        "$message" \
        <<'PY_TASK_EXECUTE_PASTE_ERROR' >&2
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
PY_TASK_EXECUTE_PASTE_ERROR
}


fail_transport() {
    emit_cli_error \
        "ClipboardTransportError" \
        "$1"

    exit 4
}


clipboard_file=""
executor_stdout_file=""
executor_stderr_file=""
return_package_file=""

cleanup() {
    local temp_file

    for temp_file in \
        "$clipboard_file" \
        "$executor_stdout_file" \
        "$executor_stderr_file" \
        "$return_package_file"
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


if [[ "$return_mode" -eq 1 ]]; then
    workbench_clipboard_return_require_write_method \
        "$klipper_methods"
fi


umask 077

clipboard_file="$(
    mktemp /tmp/linux-ai-workbench-task-execute-paste-clipboard-XXXXXX
)"

clipboard_mktemp_exit=$?

if \
    [[ "$clipboard_mktemp_exit" -ne 0 ]] \
    || [[ -z "$clipboard_file" ]]
then
    fail_transport \
        "Unable to create a private temporary clipboard transport file."
fi


executor_stdout_file="$(
    mktemp /tmp/linux-ai-workbench-task-execute-paste-stdout-XXXXXX
)"

executor_stdout_mktemp_exit=$?

if \
    [[ "$executor_stdout_mktemp_exit" -ne 0 ]] \
    || [[ -z "$executor_stdout_file" ]]
then
    fail_transport \
        "Unable to create a private temporary task-execute stdout file."
fi


executor_stderr_file="$(
    mktemp /tmp/linux-ai-workbench-task-execute-paste-stderr-XXXXXX
)"

executor_stderr_mktemp_exit=$?

if \
    [[ "$executor_stderr_mktemp_exit" -ne 0 ]] \
    || [[ -z "$executor_stderr_file" ]]
then
    fail_transport \
        "Unable to create a private temporary task-execute stderr file."
fi


if [[ "$return_mode" -eq 1 ]]; then
    return_package_file="$(
        mktemp /tmp/linux-ai-workbench-task-execute-paste-return-XXXXXX
    )"

    return_package_mktemp_exit=$?

    if \
        [[ "$return_package_mktemp_exit" -ne 0 ]] \
        || [[ -z "$return_package_file" ]]
    then
        workbench_clipboard_return_fail \
            "Unable to create a private temporary clipboard return package file."
    fi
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


"$PROJECT_ROOT/ai" \
    task \
    execute \
    - \
    <"$clipboard_file" \
    >"$executor_stdout_file" \
    2>"$executor_stderr_file"

executor_exit=$?


cat -- "$executor_stdout_file"
stdout_replay_exit=$?

cat -- "$executor_stderr_file" >&2
stderr_replay_exit=$?

if \
    [[ "$stdout_replay_exit" -ne 0 ]] \
    || [[ "$stderr_replay_exit" -ne 0 ]]
then
    fail_transport \
        "Unable to replay the task execute output."
fi


if [[ "$return_mode" -eq 1 ]]; then
    workbench_clipboard_return_write \
        "$qdbus_bin" \
        "$executor_exit" \
        "$executor_stdout_file" \
        "$executor_stderr_file" \
        "$return_package_file"
fi


exit "$executor_exit"
