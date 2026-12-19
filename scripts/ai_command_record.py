#!/usr/bin/env python3
"""
Create a structured record for one explicit command execution.

The runner intentionally:
- executes explicit argv without shell=True;
- runs the command once;
- captures stdout and stderr separately;
- records exit code and timing;
- records Git state before and after when available;
- does not retry, patch, fix, commit, or classify commands automatically.
"""

from __future__ import annotations

import argparse
import json
import shlex
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


SCHEMA_VERSION = 1


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def run_text_command(
    argv: list[str],
    cwd: Path,
) -> dict[str, Any]:
    try:
        result = subprocess.run(
            argv,
            cwd=cwd,
            capture_output=True,
            text=True,
            errors="replace",
            check=False,
        )
    except OSError as exc:
        return {
            "ok": False,
            "exit_code": None,
            "stdout": "",
            "stderr": "",
            "error": f"{type(exc).__name__}: {exc}",
        }

    return {
        "ok": result.returncode == 0,
        "exit_code": result.returncode,
        "stdout": result.stdout,
        "stderr": result.stderr,
        "error": None,
    }


def capture_git_state(cwd: Path) -> dict[str, Any]:
    inside_result = run_text_command(
        ["git", "rev-parse", "--is-inside-work-tree"],
        cwd,
    )

    if (
        not inside_result["ok"]
        or inside_result["stdout"].strip() != "true"
    ):
        return {
            "available": False,
            "branch": None,
            "head": None,
            "status_short": None,
        }

    branch_result = run_text_command(
        ["git", "branch", "--show-current"],
        cwd,
    )
    head_result = run_text_command(
        ["git", "rev-parse", "--short", "HEAD"],
        cwd,
    )
    status_result = run_text_command(
        ["git", "status", "--short"],
        cwd,
    )

    return {
        "available": True,
        "branch": (
            branch_result["stdout"].strip()
            if branch_result["ok"]
            else None
        ),
        "head": (
            head_result["stdout"].strip()
            if head_result["ok"]
            else None
        ),
        "status_short": (
            status_result["stdout"]
            if status_result["ok"]
            else None
        ),
    }


def classify_execution_status(
    *,
    exit_code: int | None,
    execution_error: str | None,
) -> str:
    if execution_error is not None or exit_code is None:
        return "execution_error"

    if exit_code == 0:
        return "success"

    return "command_failed"


def classify_error_class(
    *,
    execution_status: str,
    execution_error_type: str | None,
) -> str | None:
    if execution_status == "success":
        return None

    if execution_status == "command_failed":
        return "nonzero_exit"

    if execution_status != "execution_error":
        raise ValueError(
            f"Unsupported execution status: {execution_status}"
        )

    if execution_error_type == "FileNotFoundError":
        return "executable_not_found"

    if execution_error_type == "PermissionError":
        return "permission_denied"

    return "os_execution_error"


def classify_git_snapshot_change(
    *,
    git_before: dict[str, Any],
    git_after: dict[str, Any],
) -> str:
    if (
        not git_before.get("available")
        or not git_after.get("available")
    ):
        return "unavailable"

    before_snapshot = (
        git_before.get("branch"),
        git_before.get("head"),
        git_before.get("status_short"),
    )
    after_snapshot = (
        git_after.get("branch"),
        git_after.get("head"),
        git_after.get("status_short"),
    )

    if before_snapshot == after_snapshot:
        return "unchanged"

    return "changed"


def build_execution_record(
    command_argv: list[str],
    cwd: Path,
) -> dict[str, Any]:
    git_before = capture_git_state(cwd)

    started_at = utc_now_iso()
    started_perf = time.perf_counter()

    try:
        result = subprocess.run(
            command_argv,
            cwd=cwd,
            capture_output=True,
            text=True,
            errors="replace",
            check=False,
        )
        exit_code: int | None = result.returncode
        stdout = result.stdout
        stderr = result.stderr
        execution_error = None
        execution_error_type = None
    except OSError as exc:
        exit_code = None
        stdout = ""
        stderr = ""
        execution_error = f"{type(exc).__name__}: {exc}"
        execution_error_type = type(exc).__name__

    duration_ms = round(
        (time.perf_counter() - started_perf) * 1000,
        3,
    )
    finished_at = utc_now_iso()

    git_after = capture_git_state(cwd)

    execution_status = classify_execution_status(
        exit_code=exit_code,
        execution_error=execution_error,
    )
    git_snapshot_change = classify_git_snapshot_change(
        git_before=git_before,
        git_after=git_after,
    )
    error_class = classify_error_class(
        execution_status=execution_status,
        execution_error_type=execution_error_type,
    )

    return {
        "schema_version": SCHEMA_VERSION,
        "record_type": "command_execution",
        "command": {
            "argv": command_argv,
            "display": shlex.join(command_argv),
        },
        "cwd": str(cwd),
        "started_at": started_at,
        "finished_at": finished_at,
        "duration_ms": duration_ms,
        "exit_code": exit_code,
        "stdout": stdout,
        "stderr": stderr,
        "execution_error": execution_error,
        "execution_error_type": execution_error_type,
        "git": {
            "before": git_before,
            "after": git_after,
        },
        "outcome": {
            "execution_status": execution_status,
            "git_snapshot_change": git_snapshot_change,
            "error_class": error_class,
        },
        "execution_policy": {
            "mode": "explicit_argv_no_shell",
            "shell": False,
            "auto_retry": False,
            "auto_patch": False,
            "auto_fix": False,
            "auto_commit": False,
            "destructive_command_classification": False,
        },
        "share_warning": (
            "Review command arguments, stdout, and stderr for secrets "
            "or sensitive data before sharing this record externally."
        ),
    }


def write_execution_record(
    record: dict[str, Any],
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
            record,
            ensure_ascii=False,
            indent=2,
        )
        + "\n"
    )

    temporary_path.replace(output_path)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=(
            "Run one explicit command and save a structured "
            "AI-readable execution record."
        )
    )

    parser.add_argument(
        "--output",
        required=True,
        help="Path to the output JSON record.",
    )

    parser.add_argument(
        "--cwd",
        default=".",
        help="Working directory for the command. Default: current directory.",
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

    output_path = Path(args.output).expanduser().resolve()

    record = build_execution_record(
        command_argv=command_argv,
        cwd=cwd,
    )

    write_execution_record(
        record=record,
        output_path=output_path,
    )

    print(f"RECORD={output_path}")

    exit_code = record["exit_code"]

    if exit_code is None:
        print(
            "EXIT_CODE=unavailable",
            file=sys.stderr,
        )

        if record["execution_error"]:
            print(
                f"EXECUTION_ERROR={record['execution_error']}",
                file=sys.stderr,
            )

        return 127

    print(f"EXIT_CODE={exit_code}")

    return int(exit_code)


if __name__ == "__main__":
    raise SystemExit(main())
