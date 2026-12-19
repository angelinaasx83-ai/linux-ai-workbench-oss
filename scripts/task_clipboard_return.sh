#!/usr/bin/env bash


workbench_clipboard_return_fail() {
    local message="$1"

    if declare -F emit_cli_error >/dev/null 2>&1; then
        emit_cli_error \
            "ClipboardReturnTransportError" \
            "$message"
    else
        python3 - \
            "$message" \
            <<'PY_CLIPBOARD_RETURN_ERROR' >&2
import json
import sys


message = sys.argv[1]


print(
    json.dumps(
        {
            "schema_version": 1,
            "record_type": "task_cli_error",
            "error_category": "execution_error",
            "exception_type": (
                "ClipboardReturnTransportError"
            ),
            "message": message,
        },
        ensure_ascii=False,
        separators=(",", ":"),
    )
)
PY_CLIPBOARD_RETURN_ERROR
    fi

    exit 4
}


workbench_clipboard_return_require_write_method() {
    local klipper_methods="$1"

    if ! printf '%s\n' "$klipper_methods" \
        | grep -Fq 'setClipboardContents'
    then
        workbench_clipboard_return_fail \
            "KDE Klipper clipboard write method setClipboardContents is not available."
    fi
}


workbench_clipboard_return_write() {
    local qdbus_bin="$1"
    local runner_exit="$2"
    local runner_stdout_file="$3"
    local runner_stderr_file="$4"
    local return_package_file="$5"

    local build_return_exit
    local build_diagnostic_exit
    local return_text
    local return_read_exit
    local clipboard_write_exit

    if \
        [[ "$runner_exit" -eq 0 ]] \
        || [[ "$runner_exit" -eq 1 ]]
    then

        python3 - \
            "$runner_stdout_file" \
            "$return_package_file" \
            <<'PY_BUILD_TASK_RETURN_PACKAGE_SHARED'
from __future__ import annotations

import json
from pathlib import Path
import sys


stdout_file = Path(sys.argv[1])
return_file = Path(sys.argv[2])

stdout_text = stdout_file.read_text(
    encoding="utf-8"
)

summary = json.loads(
    stdout_text
)

if not isinstance(summary, dict):
    raise SystemExit(
        "TASK_RETURN_INVALID_RESULT: "
        "runner stdout must contain one JSON object."
    )

if summary.get("record_type") != "task_cli_result":
    raise SystemExit(
        "TASK_RETURN_INVALID_RESULT: "
        "runner stdout is not a task_cli_result."
    )

required_fields = (
    "task_id",
    "terminal_outcome",
    "task_success",
    "current_state",
    "report_path",
    "digest_path",
)

for field_name in required_fields:
    if field_name not in summary:
        raise SystemExit(
            "TASK_RETURN_INVALID_RESULT: "
            f"missing required field {field_name!r}."
        )

digest_path = Path(
    str(
        summary["digest_path"]
    )
)

if not digest_path.is_file():
    raise SystemExit(
        "TASK_RETURN_DIGEST_MISSING: "
        f"digest file does not exist: {digest_path}"
    )

digest_text = digest_path.read_text(
    encoding="utf-8"
)

return_text = f"""# Linux AI Workbench Task Result

## Execution summary

- Task ID: `{summary["task_id"]}`
- Terminal outcome: `{summary["terminal_outcome"]}`
- Task success: `{summary["task_success"]}`
- Current state: `{summary["current_state"]}`
- Report path: `{summary["report_path"]}`
- Digest path: `{summary["digest_path"]}`

## Proof digest

{digest_text.rstrip()}
"""

return_file.write_text(
    return_text,
    encoding="utf-8",
)
PY_BUILD_TASK_RETURN_PACKAGE_SHARED

        build_return_exit=$?

        if [[ "$build_return_exit" -ne 0 ]]; then
            workbench_clipboard_return_fail \
                "Unable to build a compact proof-report return package."
        fi

    elif \
        [[ "$runner_exit" -eq 2 ]] \
        || [[ "$runner_exit" -eq 3 ]]
    then

        python3 - \
            "$runner_stderr_file" \
            "$return_package_file" \
            "$runner_exit" \
            <<'PY_BUILD_TASK_DIAGNOSTIC_RETURN_SHARED'
from __future__ import annotations

import json
from pathlib import Path
import sys


stderr_file = Path(sys.argv[1])
return_file = Path(sys.argv[2])
runner_exit = int(sys.argv[3])

stderr_text = stderr_file.read_text(
    encoding="utf-8"
)

error = json.loads(
    stderr_text
)

if not isinstance(error, dict):
    raise SystemExit(
        "TASK_RETURN_INVALID_DIAGNOSTIC: "
        "runner stderr must contain one JSON object."
    )

if error.get("record_type") != "task_cli_error":
    raise SystemExit(
        "TASK_RETURN_INVALID_DIAGNOSTIC: "
        "runner stderr is not a task_cli_error."
    )

required_fields = (
    "error_category",
    "exception_type",
    "message",
)

for field_name in required_fields:
    if field_name not in error:
        raise SystemExit(
            "TASK_RETURN_INVALID_DIAGNOSTIC: "
            f"missing required field {field_name!r}."
        )

return_text = f"""# Linux AI Workbench Task Diagnostic

## Execution summary

- Exit code: `{runner_exit}`
- Error category: `{error["error_category"]}`
- Exception type: `{error["exception_type"]}`

## Diagnostic

{error["message"]}
"""

return_file.write_text(
    return_text,
    encoding="utf-8",
)
PY_BUILD_TASK_DIAGNOSTIC_RETURN_SHARED

        build_diagnostic_exit=$?

        if [[ "$build_diagnostic_exit" -ne 0 ]]; then
            workbench_clipboard_return_fail \
                "Unable to build a compact task diagnostic return package."
        fi

    else
        return 0
    fi


    return_text="$(
        cat -- "$return_package_file"
    )"
    return_read_exit=$?

    if [[ "$return_read_exit" -ne 0 ]]; then
        if \
            [[ "$runner_exit" -eq 0 ]] \
            || [[ "$runner_exit" -eq 1 ]]
        then
            workbench_clipboard_return_fail \
                "Unable to read the compact proof-report return package."
        else
            workbench_clipboard_return_fail \
                "Unable to read the compact task diagnostic return package."
        fi
    fi


    "$qdbus_bin" \
        org.kde.klipper \
        /klipper \
        org.kde.klipper.klipper.setClipboardContents \
        "$return_text" \
        >/dev/null \
        2>&1

    clipboard_write_exit=$?

    if [[ "$clipboard_write_exit" -ne 0 ]]; then
        if \
            [[ "$runner_exit" -eq 0 ]] \
            || [[ "$runner_exit" -eq 1 ]]
        then
            workbench_clipboard_return_fail \
                "Unable to write the compact proof-report return package to KDE Klipper."
        else
            workbench_clipboard_return_fail \
                "Unable to write the compact task diagnostic return package to KDE Klipper."
        fi
    fi
}
