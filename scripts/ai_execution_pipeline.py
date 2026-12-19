#!/usr/bin/env python3
"""
Run one explicit command and produce both:
- a structured command execution record;
- a validated AI-readable task package.

The pipeline intentionally:
- executes explicit argv without shell=True;
- executes the target command exactly once;
- preserves the command execution result;
- does not call an AI model;
- does not retry, patch, fix, or commit.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import Any

from ai_command_record import (
    build_execution_record,
    write_execution_record,
)
from ai_task_package import (
    DEFAULT_MAX_STREAM_CHARS,
    build_ai_task_package,
    write_ai_task_package,
)


def run_execution_pipeline(
    *,
    command_argv: list[str],
    cwd: Path,
    record_output_path: Path,
    package_output_path: Path,
    max_stream_chars: int = DEFAULT_MAX_STREAM_CHARS,
) -> dict[str, Any]:
    execution_record = build_execution_record(
        command_argv=command_argv,
        cwd=cwd,
    )

    write_execution_record(
        record=execution_record,
        output_path=record_output_path,
    )

    task_package = build_ai_task_package(
        execution_record=execution_record,
        max_stream_chars=max_stream_chars,
    )

    write_ai_task_package(
        package=task_package,
        output_path=package_output_path,
    )

    return {
        "execution_record": execution_record,
        "task_package": task_package,
        "record_output_path": str(record_output_path),
        "package_output_path": str(package_output_path),
    }


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=(
            "Run one explicit command, save its structured execution "
            "record, and build a validated AI-readable task package."
        )
    )

    parser.add_argument(
        "--record-output",
        required=True,
        help="Path to the execution-record JSON output.",
    )

    parser.add_argument(
        "--package-output",
        required=True,
        help="Path to the AI task-package JSON output.",
    )

    parser.add_argument(
        "--cwd",
        default=".",
        help="Working directory for the command. Default: current directory.",
    )

    parser.add_argument(
        "--max-stream-chars",
        type=int,
        default=DEFAULT_MAX_STREAM_CHARS,
        help=(
            "Maximum characters included per stdout/stderr stream "
            "in the AI-facing task package."
        ),
    )

    parser.add_argument(
        "command",
        nargs=argparse.REMAINDER,
        help="Command argv after --.",
    )

    return parser.parse_args()


def main() -> int:
    args = parse_args()

    command_argv = list(args.command)

    if command_argv and command_argv[0] == "--":
        command_argv = command_argv[1:]

    if not command_argv:
        print(
            "ERROR: no command provided. Use -- before the command.",
            file=sys.stderr,
        )
        return 2

    cwd = Path(args.cwd).expanduser().resolve()

    if not cwd.is_dir():
        print(
            f"ERROR: working directory does not exist: {cwd}",
            file=sys.stderr,
        )
        return 2

    record_output_path = (
        Path(args.record_output)
        .expanduser()
        .resolve()
    )
    package_output_path = (
        Path(args.package_output)
        .expanduser()
        .resolve()
    )

    if record_output_path == package_output_path:
        print(
            "ERROR: record output and package output "
            "must be different files.",
            file=sys.stderr,
        )
        return 2

    try:
        result = run_execution_pipeline(
            command_argv=command_argv,
            cwd=cwd,
            record_output_path=record_output_path,
            package_output_path=package_output_path,
            max_stream_chars=args.max_stream_chars,
        )
    except (OSError, ValueError) as exc:
        print(
            f"ERROR: {type(exc).__name__}: {exc}",
            file=sys.stderr,
        )
        return 2

    execution_record = result["execution_record"]

    print(f"RECORD={record_output_path}")
    print(f"PACKAGE={package_output_path}")

    exit_code = execution_record["exit_code"]

    if exit_code is None:
        print(
            "EXIT_CODE=unavailable",
            file=sys.stderr,
        )

        if execution_record["execution_error"]:
            print(
                "EXECUTION_ERROR="
                f"{execution_record['execution_error']}",
                file=sys.stderr,
            )

        return 127

    print(f"EXIT_CODE={exit_code}")

    return int(exit_code)


if __name__ == "__main__":
    raise SystemExit(main())
