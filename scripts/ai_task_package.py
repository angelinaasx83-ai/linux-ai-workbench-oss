#!/usr/bin/env python3
"""
Build a compact AI-readable task package from one structured
command execution record.

The builder intentionally:
- reads an existing execution record;
- preserves observed execution evidence;
- does not execute commands;
- does not call an AI model;
- does not retry, patch, fix, or commit.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any


TASK_PACKAGE_SCHEMA_VERSION = 3
SUPPORTED_EXECUTION_RECORD_SCHEMA_VERSION = 1
DEFAULT_MAX_STREAM_CHARS = 12_000
TRUNCATION_MARKER = (
    "\n...[TRUNCATED BY AI TASK PACKAGE]...\n"
)


def project_text_stream(
    text: str,
    *,
    max_chars: int,
) -> dict[str, Any]:
    if max_chars <= len(TRUNCATION_MARKER):
        raise ValueError(
            "max_chars must be larger than the truncation marker."
        )

    original_char_count = len(text)

    if original_char_count <= max_chars:
        return {
            "text": text,
            "original_char_count": original_char_count,
            "included_char_count": original_char_count,
            "truncated": False,
        }

    available_chars = max_chars - len(TRUNCATION_MARKER)
    head_chars = available_chars // 2
    tail_chars = available_chars - head_chars

    projected_text = (
        text[:head_chars]
        + TRUNCATION_MARKER
        + text[-tail_chars:]
    )

    return {
        "text": projected_text,
        "original_char_count": original_char_count,
        "included_char_count": len(projected_text),
        "truncated": True,
    }


def validate_execution_record_contract(
    execution_record: dict[str, Any],
) -> None:
    if not isinstance(execution_record, dict):
        raise ValueError(
            "Execution record must be a JSON object."
        )

    if (
        execution_record.get("schema_version")
        != SUPPORTED_EXECUTION_RECORD_SCHEMA_VERSION
    ):
        raise ValueError(
            "Unsupported execution record schema version: "
            f"{execution_record.get('schema_version')!r}"
        )

    if execution_record.get("record_type") != "command_execution":
        raise ValueError(
            "Unsupported source record type: "
            f"{execution_record.get('record_type')!r}"
        )

    command = execution_record.get("command")

    if not isinstance(command, dict):
        raise ValueError(
            "Execution record command must be an object."
        )

    command_argv = command.get("argv")

    if (
        not isinstance(command_argv, list)
        or not command_argv
        or not all(
            isinstance(argument, str)
            for argument in command_argv
        )
    ):
        raise ValueError(
            "Execution record command.argv must be a "
            "non-empty list of strings."
        )

    if not isinstance(command.get("display"), str):
        raise ValueError(
            "Execution record command.display must be a string."
        )

    if not isinstance(execution_record.get("cwd"), str):
        raise ValueError(
            "Execution record cwd must be a string."
        )

    exit_code = execution_record.get("exit_code")

    if (
        exit_code is not None
        and type(exit_code) is not int
    ):
        raise ValueError(
            "Execution record exit_code must be an integer or null."
        )

    for field_name in ("stdout", "stderr"):
        if not isinstance(
            execution_record.get(field_name),
            str,
        ):
            raise ValueError(
                f"Execution record {field_name} must be a string."
            )

    execution_error = execution_record.get("execution_error")
    execution_error_type = execution_record.get(
        "execution_error_type"
    )

    if (
        execution_error is not None
        and not isinstance(execution_error, str)
    ):
        raise ValueError(
            "Execution record execution_error must be "
            "a string or null."
        )

    if (
        execution_error_type is not None
        and not isinstance(execution_error_type, str)
    ):
        raise ValueError(
            "Execution record execution_error_type must be "
            "a string or null."
        )

    outcome = execution_record.get("outcome")

    if not isinstance(outcome, dict):
        raise ValueError(
            "Execution record outcome must be an object."
        )

    execution_status = outcome.get("execution_status")

    if execution_status not in {
        "success",
        "command_failed",
        "execution_error",
    }:
        raise ValueError(
            "Unsupported execution status: "
            f"{execution_status!r}"
        )

    if outcome.get("git_snapshot_change") not in {
        "unchanged",
        "changed",
        "unavailable",
    }:
        raise ValueError(
            "Unsupported Git snapshot change status: "
            f"{outcome.get('git_snapshot_change')!r}"
        )

    error_class = outcome.get("error_class")

    if execution_status == "success":
        if exit_code != 0:
            raise ValueError(
                "Success execution status requires exit_code 0."
            )

        if execution_error is not None:
            raise ValueError(
                "Success execution status requires no "
                "execution_error."
            )

        if execution_error_type is not None:
            raise ValueError(
                "Success execution status requires no "
                "execution_error_type."
            )

        if error_class is not None:
            raise ValueError(
                "Success execution status requires null "
                "error_class."
            )

    elif execution_status == "command_failed":
        if (
            type(exit_code) is not int
            or exit_code == 0
        ):
            raise ValueError(
                "Command-failed execution status requires "
                "a nonzero integer exit_code."
            )

        if execution_error is not None:
            raise ValueError(
                "Command-failed execution status requires no "
                "execution_error."
            )

        if execution_error_type is not None:
            raise ValueError(
                "Command-failed execution status requires no "
                "execution_error_type."
            )

        if error_class != "nonzero_exit":
            raise ValueError(
                "Command-failed execution status requires "
                "error_class 'nonzero_exit'."
            )

    else:
        if exit_code is not None:
            raise ValueError(
                "Execution-error status requires null exit_code."
            )

        if not execution_error:
            raise ValueError(
                "Execution-error status requires execution_error."
            )

        if not execution_error_type:
            raise ValueError(
                "Execution-error status requires "
                "execution_error_type."
            )

        if error_class not in {
            "executable_not_found",
            "permission_denied",
            "os_execution_error",
        }:
            raise ValueError(
                "Execution-error status has unsupported "
                f"error_class: {error_class!r}"
            )

    git_state = execution_record.get("git")

    if not isinstance(git_state, dict):
        raise ValueError(
            "Execution record git state must be an object."
        )

    if not isinstance(
        execution_record.get("execution_policy"),
        dict,
    ):
        raise ValueError(
            "Execution record execution_policy must be an object."
        )

    if not isinstance(
        execution_record.get("share_warning"),
        str,
    ):
        raise ValueError(
            "Execution record share_warning must be a string."
        )


def build_sensitive_data_review(
    execution_record: dict[str, Any],
) -> dict[str, Any]:
    fields_requiring_review = [
        "evidence.command.argv",
    ]

    if execution_record.get("cwd"):
        fields_requiring_review.append(
            "evidence.cwd"
        )

    if execution_record.get("stdout"):
        fields_requiring_review.append(
            "evidence.stdout"
        )

    if execution_record.get("stderr"):
        fields_requiring_review.append(
            "evidence.stderr"
        )

    if execution_record.get("execution_error"):
        fields_requiring_review.append(
            "evidence.execution_error"
        )

    git_state = execution_record.get("git")

    if isinstance(git_state, dict):
        git_before = git_state.get("before")
        git_after = git_state.get("after")

        git_available = any(
            isinstance(snapshot, dict)
            and snapshot.get("available") is True
            for snapshot in (
                git_before,
                git_after,
            )
        )

        if git_available:
            fields_requiring_review.append(
                "evidence.git"
            )

    return {
        "required": True,
        "automatic_detection_performed": False,
        "automatic_redaction_performed": False,
        "fields_requiring_review": fields_requiring_review,
        "reason": (
            "Review these fields for secrets or sensitive data "
            "before sharing the package externally."
        ),
    }


def build_ai_task_package(
    execution_record: dict[str, Any],
    *,
    max_stream_chars: int = DEFAULT_MAX_STREAM_CHARS,
) -> dict[str, Any]:
    validate_execution_record_contract(
        execution_record=execution_record,
    )

    command = execution_record["command"]
    outcome = execution_record["outcome"]
    git_state = execution_record["git"]

    stdout = execution_record.get("stdout")
    stderr = execution_record.get("stderr")

    if not isinstance(stdout, str):
        raise ValueError(
            "Execution record stdout must be a string."
        )

    if not isinstance(stderr, str):
        raise ValueError(
            "Execution record stderr must be a string."
        )

    stdout_projection = project_text_stream(
        stdout,
        max_chars=max_stream_chars,
    )
    stderr_projection = project_text_stream(
        stderr,
        max_chars=max_stream_chars,
    )

    sensitive_data_review = build_sensitive_data_review(
        execution_record=execution_record,
    )

    return {
        "schema_version": TASK_PACKAGE_SCHEMA_VERSION,
        "package_type": "ai_command_execution_task",
        "task": {
            "kind": "command_execution_analysis",
            "goal": (
                "Explain the observed command outcome and identify "
                "safe next diagnostic steps using only supplied evidence."
            ),
        },
        "source_record": {
            "schema_version": execution_record.get(
                "schema_version"
            ),
            "record_type": execution_record.get(
                "record_type"
            ),
        },
        "evidence": {
            "command": command,
            "cwd": execution_record.get("cwd"),
            "exit_code": execution_record.get("exit_code"),
            "stdout": stdout_projection["text"],
            "stderr": stderr_projection["text"],
            "execution_error": execution_record.get(
                "execution_error"
            ),
            "execution_error_type": execution_record.get(
                "execution_error_type"
            ),
            "outcome": outcome,
            "git": git_state,
            "execution_policy": execution_record.get(
                "execution_policy"
            ),
        },
        "output_projection": {
            "max_stream_chars": max_stream_chars,
            "stdout": {
                "original_char_count": stdout_projection[
                    "original_char_count"
                ],
                "included_char_count": stdout_projection[
                    "included_char_count"
                ],
                "truncated": stdout_projection["truncated"],
            },
            "stderr": {
                "original_char_count": stderr_projection[
                    "original_char_count"
                ],
                "included_char_count": stderr_projection[
                    "included_char_count"
                ],
                "truncated": stderr_projection["truncated"],
            },
        },
        "safety": {
            "external_share_review_required": True,
            "share_warning": execution_record.get(
                "share_warning"
            ),
            "sensitive_data_review": sensitive_data_review,
        },
        "package_policy": {
            "analysis_only": True,
            "ai_call_performed": False,
            "auto_retry": False,
            "auto_patch": False,
            "auto_fix": False,
            "auto_commit": False,
        },
    }


def write_ai_task_package(
    package: dict[str, Any],
    output_path: Path,
) -> None:
    output_path.parent.mkdir(
        parents=True,
        exist_ok=True,
    )

    temporary_path = output_path.with_name(
        f"{output_path.name}.tmp"
    )

    temporary_path.write_text(
        json.dumps(
            package,
            ensure_ascii=False,
            indent=2,
        )
        + "\n"
    )

    temporary_path.replace(output_path)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=(
            "Build a compact AI-readable task package from one "
            "structured command execution record."
        )
    )

    parser.add_argument(
        "--input",
        required=True,
        help="Path to the input execution-record JSON file.",
    )

    parser.add_argument(
        "--output",
        required=True,
        help="Path to the output AI task-package JSON file.",
    )

    parser.add_argument(
        "--max-stream-chars",
        type=int,
        default=DEFAULT_MAX_STREAM_CHARS,
        help=(
            "Maximum characters included per stdout/stderr stream "
            f"in the AI-facing package. Default: "
            f"{DEFAULT_MAX_STREAM_CHARS}."
        ),
    )

    return parser.parse_args()


def main() -> int:
    args = parse_args()

    input_path = Path(args.input).expanduser().resolve()
    output_path = Path(args.output).expanduser().resolve()

    if not input_path.is_file():
        print(
            f"ERROR: input record does not exist: {input_path}",
            file=sys.stderr,
        )
        return 2

    try:
        execution_record = json.loads(
            input_path.read_text()
        )

        package = build_ai_task_package(
            execution_record=execution_record,
            max_stream_chars=args.max_stream_chars,
        )
    except (
        OSError,
        json.JSONDecodeError,
        ValueError,
    ) as exc:
        print(
            f"ERROR: {type(exc).__name__}: {exc}",
            file=sys.stderr,
        )
        return 2

    write_ai_task_package(
        package=package,
        output_path=output_path,
    )

    print(f"PACKAGE={output_path}")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
