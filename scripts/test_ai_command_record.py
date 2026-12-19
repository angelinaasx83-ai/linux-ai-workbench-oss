#!/usr/bin/env python3
"""
Focused tests for scripts/ai_command_record.py.
"""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
from pathlib import Path

from ai_command_record import (
    SCHEMA_VERSION,
    build_execution_record,
    classify_error_class,
    write_execution_record,
)


def test_successful_execution_record() -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        cwd = Path(temp_dir)

        record = build_execution_record(
            command_argv=[
                sys.executable,
                "-c",
                (
                    "import sys; "
                    "print('hello-out'); "
                    "print('hello-err', file=sys.stderr)"
                ),
            ],
            cwd=cwd,
        )

        assert record["schema_version"] == SCHEMA_VERSION
        assert record["record_type"] == "command_execution"
        assert record["cwd"] == str(cwd.resolve())
        assert record["exit_code"] == 0
        assert record["stdout"] == "hello-out\n"
        assert record["stderr"] == "hello-err\n"
        assert record["execution_error"] is None
        assert record["execution_error_type"] is None

        assert record["outcome"] == {
            "execution_status": "success",
            "git_snapshot_change": "unavailable",
            "error_class": None,
        }

        assert record["execution_policy"] == {
            "mode": "explicit_argv_no_shell",
            "shell": False,
            "auto_retry": False,
            "auto_patch": False,
            "auto_fix": False,
            "auto_commit": False,
            "destructive_command_classification": False,
        }

        output_path = cwd / "execution-record.json"

        write_execution_record(
            record=record,
            output_path=output_path,
        )

        loaded = json.loads(
            output_path.read_text()
        )

        assert loaded == record


def test_failing_execution_record() -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        cwd = Path(temp_dir)

        record = build_execution_record(
            command_argv=[
                sys.executable,
                "-c",
                (
                    "import sys; "
                    "print('failed-out'); "
                    "print('failed-err', file=sys.stderr); "
                    "raise SystemExit(7)"
                ),
            ],
            cwd=cwd,
        )

        assert record["exit_code"] == 7
        assert record["stdout"] == "failed-out\n"
        assert record["stderr"] == "failed-err\n"
        assert record["execution_error"] is None
        assert record["execution_error_type"] is None
        assert record["outcome"] == {
            "execution_status": "command_failed",
            "git_snapshot_change": "unavailable",
            "error_class": "nonzero_exit",
        }


def test_missing_command_execution_record() -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        cwd = Path(temp_dir)

        record = build_execution_record(
            command_argv=[
                "__ai_workbench_command_that_does_not_exist__",
            ],
            cwd=cwd,
        )

        assert record["exit_code"] is None
        assert record["stdout"] == ""
        assert record["stderr"] == ""
        assert record["execution_error"]
        assert (
            record["execution_error_type"]
            == "FileNotFoundError"
        )
        assert record["outcome"] == {
            "execution_status": "execution_error",
            "git_snapshot_change": "unavailable",
            "error_class": "executable_not_found",
        }


def test_error_classification_contract() -> None:
    assert (
        classify_error_class(
            execution_status="success",
            execution_error_type=None,
        )
        is None
    )

    assert (
        classify_error_class(
            execution_status="command_failed",
            execution_error_type=None,
        )
        == "nonzero_exit"
    )

    assert (
        classify_error_class(
            execution_status="execution_error",
            execution_error_type="FileNotFoundError",
        )
        == "executable_not_found"
    )

    assert (
        classify_error_class(
            execution_status="execution_error",
            execution_error_type="PermissionError",
        )
        == "permission_denied"
    )

    assert (
        classify_error_class(
            execution_status="execution_error",
            execution_error_type="OSError",
        )
        == "os_execution_error"
    )


def test_git_snapshot_change_classification() -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        cwd = Path(temp_dir)

        subprocess.run(
            ["git", "init", "-q"],
            cwd=cwd,
            capture_output=True,
            text=True,
            check=True,
        )

        read_only_record = build_execution_record(
            command_argv=[
                sys.executable,
                "-c",
                "print('read-only')",
            ],
            cwd=cwd,
        )

        assert read_only_record["exit_code"] == 0
        assert read_only_record["outcome"] == {
            "execution_status": "success",
            "git_snapshot_change": "unchanged",
            "error_class": None,
        }

        mutation_record = build_execution_record(
            command_argv=[
                sys.executable,
                "-c",
                (
                    "from pathlib import Path; "
                    "Path('created.txt').write_text('created')"
                ),
            ],
            cwd=cwd,
        )

        assert mutation_record["exit_code"] == 0
        assert mutation_record["git"]["before"]["available"] is True
        assert mutation_record["git"]["after"]["available"] is True
        assert mutation_record["git"]["before"]["status_short"] == ""
        assert (
            mutation_record["git"]["after"]["status_short"]
            == "?? created.txt\n"
        )
        assert mutation_record["outcome"] == {
            "execution_status": "success",
            "git_snapshot_change": "changed",
            "error_class": None,
        }


def main() -> None:
    test_successful_execution_record()
    test_failing_execution_record()
    test_missing_command_execution_record()
    test_error_classification_contract()
    test_git_snapshot_change_classification()

    print("OK: ai command record tests passed")


if __name__ == "__main__":
    main()
