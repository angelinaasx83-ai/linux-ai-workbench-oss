#!/usr/bin/env bash
set -u

source "$(dirname -- "${BASH_SOURCE[0]}")/task_clipboard_return.sh"

SCRIPT_DIR="$(
    cd -- "$(dirname -- "${BASH_SOURCE[0]}")" 2>/dev/null &&
    pwd -P
)"

TASK_RUNNER="$SCRIPT_DIR/ai_task_runner.py"

return_mode=0

if [[ "$#" -gt 1 ]]; then
    printf 'ERROR: task_paste.sh accepts only the optional --return flag.\n' >&2
    exit 2
fi

if [[ "$#" -eq 1 ]]; then
    if [[ "$1" != "--return" ]]; then
        printf 'ERROR: unknown task_paste.sh option: %s\n' "$1" >&2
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
        <<'PY_TASK_PASTE_ERROR_72C1' >&2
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
PY_TASK_PASTE_ERROR_72C1
}


fail_transport() {
    emit_cli_error \
        "ClipboardTransportError" \
        "$1"

    exit 4
}


fail_return_transport() {
    workbench_clipboard_return_fail "$1"
}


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
    mktemp /tmp/linux-ai-workbench-task-paste-clipboard-XXXXXX
)"
clipboard_mktemp_exit=$?

if \
    [[ "$clipboard_mktemp_exit" -ne 0 ]] \
    || [[ -z "$clipboard_file" ]]
then
    fail_transport \
        "Unable to create a private temporary clipboard transport file."
fi


runner_stdout_file="$(
    mktemp /tmp/linux-ai-workbench-task-paste-stdout-XXXXXX
)"
stdout_mktemp_exit=$?

if \
    [[ "$stdout_mktemp_exit" -ne 0 ]] \
    || [[ -z "$runner_stdout_file" ]]
then
    rm -f -- "$clipboard_file"

    fail_transport \
        "Unable to create a private temporary runner stdout file."
fi


runner_stderr_file="$(
    mktemp /tmp/linux-ai-workbench-task-paste-stderr-XXXXXX
)"
stderr_mktemp_exit=$?

if \
    [[ "$stderr_mktemp_exit" -ne 0 ]] \
    || [[ -z "$runner_stderr_file" ]]
then
    rm -f -- \
        "$clipboard_file" \
        "$runner_stdout_file"

    fail_transport \
        "Unable to create a private temporary runner stderr file."
fi


return_package_file=""

if [[ "$return_mode" -eq 1 ]]; then
    return_package_file="$(
        mktemp /tmp/linux-ai-workbench-task-return-package-XXXXXX
    )"
    return_mktemp_exit=$?

    if \
        [[ "$return_mktemp_exit" -ne 0 ]] \
        || [[ -z "$return_package_file" ]]
    then
        rm -f -- \
            "$clipboard_file" \
            "$runner_stdout_file" \
            "$runner_stderr_file"

        fail_return_transport \
            "Unable to create a private temporary return-package file."
    fi
fi


cleanup() {
    rm -f -- \
        "$clipboard_file" \
        "$runner_stdout_file" \
        "$runner_stderr_file"

    if [[ -n "$return_package_file" ]]; then
        rm -f -- "$return_package_file"
    fi
}

trap cleanup EXIT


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
    run \
    -- \
    - \
    <"$clipboard_file" \
    >"$runner_stdout_file" \
    2>"$runner_stderr_file"

runner_exit=$?


cat -- "$runner_stdout_file"
stdout_replay_exit=$?

cat -- "$runner_stderr_file" >&2
stderr_replay_exit=$?

if \
    [[ "$stdout_replay_exit" -ne 0 ]] \
    || [[ "$stderr_replay_exit" -ne 0 ]]
then
    fail_transport \
        "Unable to replay the TaskSpec runner output."
fi


if [[ "$return_mode" -eq 1 ]]; then
    workbench_clipboard_return_write \
        "$qdbus_bin" \
        "$runner_exit" \
        "$runner_stdout_file" \
        "$runner_stderr_file" \
        "$return_package_file"
fi

exit "$runner_exit"
